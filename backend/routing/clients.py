"""Clients for the free, key-less APIs used by the planner.

Every capability has a fallback chain, because the public servers rate-limit
by IP and shared hosting IPs hit those limits often:

- Geocoding: preset cities resolve locally, then Nominatim (cached).
- Routing: OSRM (router.project-osrm.org), then the OSRM-compatible
  routing.openstreetmap.de, then Valhalla (valhalla1.openstreetmap.de).
  All three are mapped to the same internal route shape.
- Weather: Open-Meteo (one batched call), then MET Norway's
  locationforecast (one call per ~0.1-degree grid cell, cached).

Only the standard library is used, so the backend has a single dependency
(Django itself). Transient failures (HTTP 429 / 5xx, connection errors) are
retried with backoff, honouring Retry-After when present, and a provider
that just failed is put on a short cooldown so repeat plans go straight to
the next provider instead of re-hitting a rate limit. Error messages name
the provider, e.g. "Routing service (OSRM) is rate-limited (HTTP 429)".

Every call accepts a ``deadline`` (a ``time.monotonic()`` timestamp). The
planner sets one overall budget for a plan, and timeouts, retries and
fallback attempts all shrink to fit inside it, so a slow provider chain can
never stack up into a request that outlives the web server's worker timeout
(which used to surface in the browser as a bare "Failed to fetch").
"""
import copy
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep

USER_AGENT = "weather-truck-routing/1.0 (assessment project)"
# Per-attempt timeout. Deliberately short: a provider that has not answered
# in 8s is better replaced by the next one in the chain than waited on.
TIMEOUT = 8

# Retry policy for transient upstream failures. One retry is enough when
# there is a whole fallback chain behind it; more just multiplies latency.
MAX_RETRIES = 1                 # so up to 2 attempts in total
RETRY_BACKOFF_SECONDS = (0.5, 1.5)  # wait before retry 1, then retry 2
MAX_RETRY_AFTER_SECONDS = 2     # cap on a server-provided Retry-After

# After a provider fails, skip it for this long (unless every provider in
# the chain is cooling down, in which case we try them all anyway).
PROVIDER_COOLDOWN_SECONDS = 300
_provider_cooldowns: dict[str, float] = {}
_provider_cooldowns_lock = threading.Lock()

# The cities offered as presets in the UI. Resolving them locally keeps the
# common path off Nominatim entirely.
PRESET_CITIES = {
    "Dallas, TX": (32.7767, -96.7970),
    "Houston, TX": (29.7604, -95.3698),
    "Chicago, IL": (41.8781, -87.6298),
    "Denver, CO": (39.7392, -104.9903),
    "Kansas City, MO": (39.0997, -94.5786),
    "Atlanta, GA": (33.7490, -84.3880),
    "Nashville, TN": (36.1627, -86.7816),
    "Phoenix, AZ": (33.4484, -112.0740),
    "Salt Lake City, UT": (40.7608, -111.8910),
    "St. Louis, MO": (38.6270, -90.1994),
}


def _normalise_place(query: str) -> str:
    """Lowercase, drop punctuation and collapse whitespace for matching."""
    return re.sub(r"\s+", " ", re.sub(r"[.,]", " ", query.lower())).strip()


# Lookup by normalised "city st" and by bare city name ("dallas").
_PRESET_LOOKUP = {}
for _name, _coords in PRESET_CITIES.items():
    _PRESET_LOOKUP[_normalise_place(_name)] = (_name, _coords)
    _PRESET_LOOKUP[_normalise_place(_name.split(",")[0])] = (_name, _coords)


class UpstreamError(Exception):
    """Raised when an external API cannot be reached or returns no data.

    The message names the provider so logs and the UI can say which service
    failed instead of a generic "upstream error".
    """

    def __init__(self, message: str, provider: str | None = None):
        super().__init__(message)
        self.provider = provider


def _retry_wait(exc: urllib.error.HTTPError, attempt: int) -> float:
    """Seconds to wait before the next attempt, honouring Retry-After."""
    retry_after = exc.headers.get("Retry-After") if exc.headers else None
    if retry_after:
        try:
            return min(max(float(retry_after), 0), MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass  # HTTP-date form: fall through to the default backoff
    return RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]


def _remaining(deadline: float | None) -> float | None:
    """Seconds left until ``deadline``, or None when there is no deadline."""
    return None if deadline is None else deadline - monotonic()


def _get_json(url: str, provider: str = "Upstream service",
              data: bytes | None = None, headers: dict | None = None,
              deadline: float | None = None):
    """GET (or POST, when ``data`` is given) JSON, retrying rate limits
    (429), server errors (5xx) and connection failures with backoff. Other
    HTTP errors fail immediately. Errors name ``provider``. When a
    ``deadline`` is given, the per-attempt timeout and any retry wait are
    clipped to the time left, and no attempt starts once it has passed."""
    request = urllib.request.Request(
        url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    last_error: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        remaining = _remaining(deadline)
        if remaining is not None and remaining <= 0.2:
            raise UpstreamError(
                f"{provider} timed out (plan deadline reached)", provider=provider
            )
        timeout = TIMEOUT if remaining is None else min(TIMEOUT, remaining)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code != 429 and exc.code < 500:
                break
            if attempt < MAX_RETRIES:
                wait = _retry_wait(exc, attempt)
                remaining = _remaining(deadline)
                if remaining is not None and remaining <= wait + 0.5:
                    break  # no budget for a retry; let the chain move on
                sleep(wait)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]
                remaining = _remaining(deadline)
                if remaining is not None and remaining <= wait + 0.5:
                    break
                sleep(wait)
        except Exception as exc:  # e.g. malformed JSON: retrying will not help
            raise UpstreamError(
                f"{provider} returned an unreadable response", provider=provider
            ) from exc
    if isinstance(last_error, urllib.error.HTTPError):
        if last_error.code == 429:
            message = f"{provider} is rate-limited (HTTP 429)"
        else:
            message = f"{provider} returned HTTP {last_error.code}"
    else:
        reason = getattr(last_error, "reason", last_error)
        message = f"{provider} could not be reached ({reason})"
    raise UpstreamError(message, provider=provider) from last_error


def _cool_down(provider: str) -> None:
    with _provider_cooldowns_lock:
        _provider_cooldowns[provider] = monotonic() + PROVIDER_COOLDOWN_SECONDS


def _available(providers: list[str]) -> list[str]:
    """Providers not on cooldown, in chain order. If all are cooling down,
    return the full chain: trying anyway beats failing without asking."""
    now = monotonic()
    with _provider_cooldowns_lock:
        ready = [p for p in providers if _provider_cooldowns.get(p, 0) <= now]
    return ready or list(providers)


# --------------------------------------------------------------------------
# Geocoding
# --------------------------------------------------------------------------

# Geocoding a place rarely changes, so cache hits for the life of the
# process; this also keeps repeat plans off Nominatim.
_geocode_cache: dict[str, dict] = {}
_geocode_cache_lock = threading.Lock()


def geocode(query: str, deadline: float | None = None) -> dict:
    """Resolve a place name to {name, lat, lon}.

    Preset cities are answered locally; anything else goes to Nominatim
    (cached in memory after the first lookup).
    """
    key = _normalise_place(query)
    preset = _PRESET_LOOKUP.get(key)
    if preset:
        name, (lat, lon) = preset
        return {"name": name, "lat": lat, "lon": lon}

    with _geocode_cache_lock:
        cached = _geocode_cache.get(key)
    if cached:
        return dict(cached)

    params = urllib.parse.urlencode({"q": query, "format": "json", "limit": 1})
    results = _get_json(
        f"https://nominatim.openstreetmap.org/search?{params}",
        provider="Geocoding service (Nominatim)",
        deadline=deadline,
    )
    if not results:
        raise UpstreamError(f"Could not find a place called '{query}'.")
    hit = results[0]
    place = {"name": hit["display_name"], "lat": float(hit["lat"]), "lon": float(hit["lon"])}
    with _geocode_cache_lock:
        _geocode_cache[key] = place
    return dict(place)


# --------------------------------------------------------------------------
# Routing: OSRM -> OSRM (OpenStreetMap.de) -> Valhalla
#
# Internal route shape (what the planner consumes, whoever produced it):
#   {"distance": metres, "duration": seconds,
#    "geometry": {"coordinates": [[lon, lat], ...]}}
# --------------------------------------------------------------------------

ROUTING_PROVIDERS = [
    "Routing service (OSRM)",
    "Routing service (OSRM, OpenStreetMap.de)",
    "Routing service (Valhalla)",
]
_OSRM_HOSTS = {
    ROUTING_PROVIDERS[0]: "https://router.project-osrm.org/route/v1/driving",
    ROUTING_PROVIDERS[1]: "https://routing.openstreetmap.de/routed-car/route/v1/driving",
}


def _osrm_routes(provider: str, points: list[dict], alternatives: int,
                 deadline: float | None = None) -> list[dict]:
    coords = ";".join(f"{p['lon']},{p['lat']}" for p in points)
    params = urllib.parse.urlencode({
        "alternatives": alternatives,
        "overview": "full",
        "geometries": "geojson",
    })
    data = _get_json(f"{_OSRM_HOSTS[provider]}/{coords}?{params}", provider=provider,
                     deadline=deadline)
    if data.get("code") != "Ok" or not data.get("routes"):
        raise UpstreamError(
            f"{provider} could not find a driving route", provider=provider
        )
    return [
        {
            "distance": route["distance"],
            "duration": route["duration"],
            "geometry": route["geometry"],
        }
        for route in data["routes"]
    ]


def _decode_polyline6(encoded: str) -> list[list[float]]:
    """Decode a Valhalla shape (polyline, 1e6 precision) to [[lon, lat]]."""
    coordinates = []
    lat = lon = 0
    index = 0
    while index < len(encoded):
        for is_lon in (False, True):
            shift = result = 0
            while True:
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else result >> 1
            if is_lon:
                lon += delta
            else:
                lat += delta
        coordinates.append([lon / 1e6, lat / 1e6])
    return coordinates


def _valhalla_route(trip: dict) -> dict:
    coordinates: list[list[float]] = []
    for leg in trip.get("legs", []):
        leg_coords = _decode_polyline6(leg.get("shape", ""))
        # Adjacent legs share the waypoint; drop the duplicate joint.
        if coordinates and leg_coords and coordinates[-1] == leg_coords[0]:
            leg_coords = leg_coords[1:]
        coordinates.extend(leg_coords)
    summary = trip.get("summary", {})
    return {
        # Requested in kilometres below, so length is km.
        "distance": float(summary.get("length", 0)) * 1000,
        "duration": float(summary.get("time", 0)),
        "geometry": {"coordinates": coordinates},
    }


def _valhalla_routes(provider: str, points: list[dict], alternatives: int,
                     deadline: float | None = None) -> list[dict]:
    payload = json.dumps({
        "locations": [{"lat": p["lat"], "lon": p["lon"]} for p in points],
        "costing": "auto",
        "alternates": max(alternatives - 1, 0),
        "units": "kilometers",
    }).encode("utf-8")
    data = _get_json(
        "https://valhalla1.openstreetmap.de/route",
        provider=provider,
        data=payload,
        headers={"Content-Type": "application/json"},
        deadline=deadline,
    )
    trips = [data.get("trip")] + [alt.get("trip") for alt in data.get("alternates", [])]
    routes = [_valhalla_route(trip) for trip in trips if trip]
    routes = [r for r in routes if r["distance"] > 0 and r["geometry"]["coordinates"]]
    if not routes:
        raise UpstreamError(
            f"{provider} could not find a driving route", provider=provider
        )
    return routes


def fetch_routes(origin: dict, destination: dict, via: dict | None = None,
                 deadline: float | None = None) -> list[dict]:
    """Driving routes, trying each routing provider in turn.

    Returns internal-shape route objects (see above); with no ``via`` point
    up to three alternatives are requested.
    """
    points = [origin] + ([via] if via else []) + [destination]
    alternatives = 3 if via is None else 0
    errors = []
    for provider in _available(ROUTING_PROVIDERS):
        remaining = _remaining(deadline)
        if remaining is not None and remaining <= 0.2:
            errors.append(f"{provider} timed out (plan deadline reached)")
            break
        try:
            if provider in _OSRM_HOSTS:
                return _osrm_routes(provider, points, alternatives, deadline=deadline)
            return _valhalla_routes(provider, points, alternatives, deadline=deadline)
        except UpstreamError as exc:
            errors.append(str(exc))
            _cool_down(provider)
    raise UpstreamError("All routing services failed: " + "; ".join(errors))


# --------------------------------------------------------------------------
# Weather: Open-Meteo -> MET Norway
#
# Internal forecast shape (what the planner consumes):
#   {"times": ["2026-12-29T14:00", ...] (UTC, hourly),
#    "wind_mph": [...], "rain_in_hr": [...], "snow_in_hr": [...]}
# --------------------------------------------------------------------------

WEATHER_PROVIDERS = [
    "Weather service (Open-Meteo)",
    "Weather service (MET Norway)",
]


# Checkpoints from different routes overlap heavily along a shared corridor,
# and a 10-mile spacing on a long trip means ~100 checkpoints per route.
# Forecasts are grid data anyway, so points are deduplicated onto a
# 0.1-degree cell (~7 miles) before fetching, then mapped back. That cuts a
# Chicago-Dallas plan from ~270 weather points to roughly half.
WEATHER_GRID_DEGREES = 1  # round(lat, 1) -> 0.1-degree cells
# Open-Meteo accepts many coordinates per call, but one giant request for a
# long trip is slow and all-or-nothing; chunks fetched in parallel are both
# faster and kinder to per-request limits.
OPEN_METEO_CHUNK_SIZE = 50


def _dedupe_points(points: list[dict]) -> tuple[list[dict], list[int]]:
    """Unique points on the weather grid, plus an index per input point."""
    unique: list[dict] = []
    seen: dict[tuple, int] = {}
    indexes: list[int] = []
    for point in points:
        key = (round(point["lat"], WEATHER_GRID_DEGREES),
               round(point["lon"], WEATHER_GRID_DEGREES))
        if key not in seen:
            seen[key] = len(unique)
            unique.append({"lat": key[0], "lon": key[1]})
        indexes.append(seen[key])
    return unique, indexes


def _open_meteo_chunk(provider: str, points: list[dict],
                      deadline: float | None,
                      start_date: str | None, end_date: str | None) -> list[dict]:
    query = {
        "latitude": ",".join(str(round(p["lat"], 4)) for p in points),
        "longitude": ",".join(str(round(p["lon"], 4)) for p in points),
        "hourly": "wind_speed_10m,rain,snowfall",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "timezone": "UTC",
    }
    if start_date and end_date:
        # Only the window the plan can touch (departure, ETAs, +48h slider)
        # instead of a full week for every point.
        query["start_date"] = start_date
        query["end_date"] = end_date
    else:
        query["forecast_days"] = 7
    params = urllib.parse.urlencode(query)
    data = _get_json(f"https://api.open-meteo.com/v1/forecast?{params}",
                     provider=provider, deadline=deadline)
    # A single location returns an object, multiple return a list.
    entries = data if isinstance(data, list) else [data]
    forecasts = []
    for entry in entries:
        hourly = entry.get("hourly", {})
        forecasts.append({
            "times": hourly.get("time", []),
            "wind_mph": hourly.get("wind_speed_10m", []),
            "rain_in_hr": hourly.get("rain", []),
            "snow_in_hr": hourly.get("snowfall", []),
        })
    if len(forecasts) != len(points):
        raise UpstreamError(
            f"{provider} returned an unexpected response", provider=provider
        )
    return forecasts


def _open_meteo_weather(provider: str, points: list[dict],
                        deadline: float | None = None,
                        start_date: str | None = None,
                        end_date: str | None = None) -> list[dict]:
    chunks = [points[i:i + OPEN_METEO_CHUNK_SIZE]
              for i in range(0, len(points), OPEN_METEO_CHUNK_SIZE)]
    if len(chunks) == 1:
        return _open_meteo_chunk(provider, chunks[0], deadline, start_date, end_date)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda chunk: _open_meteo_chunk(
                provider, chunk, deadline, start_date, end_date),
            chunks,
        ))
    return [forecast for chunk in results for forecast in chunk]


# MET Norway is one call per point, so nearby checkpoints share a forecast:
# points are snapped to a 0.1-degree grid (~7 miles) and cached. Their terms
# ask clients to cache and to identify themselves (USER_AGENT above).
MET_CACHE_TTL_SECONDS = 1800
_met_cache: dict[tuple, tuple[float, dict]] = {}
_met_cache_lock = threading.Lock()
_MS_TO_MPH = 2.23694
_MM_PER_INCH = 25.4


def _met_forecast(data: dict) -> dict:
    """Map a MET Norway locationforecast response to the internal shape.

    Wind is instant m/s; precipitation is mm over the next 1 hour (or the
    next 6 hours further out, divided down). Rain vs snow comes from the
    symbol code, falling back to temperature; snowfall is water-equivalent
    inches, which understates fluffy snow but keeps the risk bands sane.
    Entries are hourly near-term and 6-hourly later, so values are held
    forward to build a plain hourly series.
    """
    series = data.get("properties", {}).get("timeseries", [])
    times, wind, rain, snow = [], [], [], []
    for position, entry in enumerate(series):
        start = datetime.fromisoformat(entry["time"].replace("Z", "+00:00"))
        if position + 1 < len(series):
            following = datetime.fromisoformat(
                series[position + 1]["time"].replace("Z", "+00:00")
            )
            span_hours = max(1, round((following - start).total_seconds() / 3600))
        else:
            span_hours = 1
        details = entry.get("data", {})
        instant = details.get("instant", {}).get("details", {})
        wind_mph = float(instant.get("wind_speed", 0) or 0) * _MS_TO_MPH
        precip_mm_hr = 0.0
        symbol = ""
        for key, hours in (("next_1_hours", 1), ("next_6_hours", 6)):
            block = details.get(key)
            if block:
                amount = block.get("details", {}).get("precipitation_amount")
                if amount is not None:
                    precip_mm_hr = float(amount) / hours
                symbol = block.get("summary", {}).get("symbol_code", "")
                break
        is_snow = "snow" in symbol or "sleet" in symbol or (
            not symbol and float(instant.get("air_temperature", 10) or 10) <= 0
        )
        precip_in_hr = precip_mm_hr / _MM_PER_INCH
        for offset in range(min(span_hours, 6)):
            moment = (start + timedelta(hours=offset)).astimezone(timezone.utc)
            times.append(moment.strftime("%Y-%m-%dT%H:00"))
            wind.append(round(wind_mph, 2))
            rain.append(0.0 if is_snow else round(precip_in_hr, 4))
            snow.append(round(precip_in_hr, 4) if is_snow else 0.0)
    return {"times": times, "wind_mph": wind, "rain_in_hr": rain, "snow_in_hr": snow}


def _met_point_weather(provider: str, lat: float, lon: float,
                       deadline: float | None = None) -> dict:
    key = (round(lat, 1), round(lon, 1))
    with _met_cache_lock:
        cached = _met_cache.get(key)
        if cached and monotonic() - cached[0] < MET_CACHE_TTL_SECONDS:
            return copy.deepcopy(cached[1])
    params = urllib.parse.urlencode({"lat": key[0], "lon": key[1]})
    data = _get_json(
        f"https://api.met.no/weatherapi/locationforecast/2.0/compact?{params}",
        provider=provider,
        deadline=deadline,
    )
    forecast = _met_forecast(data)
    if not forecast["times"]:
        raise UpstreamError(
            f"{provider} returned an unexpected response", provider=provider
        )
    with _met_cache_lock:
        _met_cache[key] = (monotonic(), copy.deepcopy(forecast))
    return forecast


def _met_weather(provider: str, points: list[dict],
                 deadline: float | None = None) -> list[dict]:
    # One call per distinct grid cell, several at a time. A long trip can
    # mean ~100 cells, so this needs real parallelism to stay in budget.
    cells = sorted({(round(p["lat"], 1), round(p["lon"], 1)) for p in points})
    with ThreadPoolExecutor(max_workers=10) as pool:
        fetched = dict(zip(cells, pool.map(
            lambda cell: _met_point_weather(provider, cell[0], cell[1], deadline),
            cells,
        )))
    return [
        copy.deepcopy(fetched[(round(p["lat"], 1), round(p["lon"], 1))])
        for p in points
    ]


def fetch_hourly_weather(points: list[dict], deadline: float | None = None,
                         start_date: str | None = None,
                         end_date: str | None = None) -> list[dict]:
    """Hourly forecast for many points, trying each weather provider.

    Points are deduplicated onto the weather grid first (see
    ``_dedupe_points``); the returned list still has one forecast per input
    point, with duplicates sharing the same forecast object.
    """
    unique, indexes = _dedupe_points(points)
    errors = []
    for provider in _available(WEATHER_PROVIDERS):
        remaining = _remaining(deadline)
        if remaining is not None and remaining <= 0.2:
            errors.append(f"{provider} timed out (plan deadline reached)")
            break
        try:
            if provider == WEATHER_PROVIDERS[0]:
                fetched = _open_meteo_weather(
                    provider, unique, deadline=deadline,
                    start_date=start_date, end_date=end_date)
            else:
                fetched = _met_weather(provider, unique, deadline=deadline)
            return [fetched[index] for index in indexes]
        except UpstreamError as exc:
            errors.append(str(exc))
            _cool_down(provider)
    raise UpstreamError("All weather services failed: " + "; ".join(errors))
