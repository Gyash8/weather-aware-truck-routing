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
TIMEOUT = 20

# Retry policy for transient upstream failures.
MAX_RETRIES = 2                 # so up to 3 attempts in total
RETRY_BACKOFF_SECONDS = (1, 3)  # wait before retry 1, then retry 2
MAX_RETRY_AFTER_SECONDS = 5     # cap on a server-provided Retry-After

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


def _get_json(url: str, provider: str = "Upstream service",
              data: bytes | None = None, headers: dict | None = None):
    """GET (or POST, when ``data`` is given) JSON, retrying rate limits
    (429), server errors (5xx) and connection failures with backoff. Other
    HTTP errors fail immediately. Errors name ``provider``."""
    request = urllib.request.Request(
        url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})}
    )
    last_error: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code != 429 and exc.code < 500:
                break
            if attempt < MAX_RETRIES:
                sleep(_retry_wait(exc, attempt))
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                sleep(RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)])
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


def geocode(query: str) -> dict:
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


def _osrm_routes(provider: str, points: list[dict], alternatives: int) -> list[dict]:
    coords = ";".join(f"{p['lon']},{p['lat']}" for p in points)
    params = urllib.parse.urlencode({
        "alternatives": alternatives,
        "overview": "full",
        "geometries": "geojson",
    })
    data = _get_json(f"{_OSRM_HOSTS[provider]}/{coords}?{params}", provider=provider)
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


def _valhalla_routes(provider: str, points: list[dict], alternatives: int) -> list[dict]:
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
    )
    trips = [data.get("trip")] + [alt.get("trip") for alt in data.get("alternates", [])]
    routes = [_valhalla_route(trip) for trip in trips if trip]
    routes = [r for r in routes if r["distance"] > 0 and r["geometry"]["coordinates"]]
    if not routes:
        raise UpstreamError(
            f"{provider} could not find a driving route", provider=provider
        )
    return routes


def fetch_routes(origin: dict, destination: dict, via: dict | None = None) -> list[dict]:
    """Driving routes, trying each routing provider in turn.

    Returns internal-shape route objects (see above); with no ``via`` point
    up to three alternatives are requested.
    """
    points = [origin] + ([via] if via else []) + [destination]
    alternatives = 3 if via is None else 0
    errors = []
    for provider in _available(ROUTING_PROVIDERS):
        try:
            if provider in _OSRM_HOSTS:
                return _osrm_routes(provider, points, alternatives)
            return _valhalla_routes(provider, points, alternatives)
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


def _open_meteo_weather(provider: str, points: list[dict]) -> list[dict]:
    params = urllib.parse.urlencode({
        "latitude": ",".join(str(round(p["lat"], 4)) for p in points),
        "longitude": ",".join(str(round(p["lon"], 4)) for p in points),
        "hourly": "wind_speed_10m,rain,snowfall",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "timezone": "UTC",
        "forecast_days": 7,
    })
    data = _get_json(f"https://api.open-meteo.com/v1/forecast?{params}", provider=provider)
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


def _met_point_weather(provider: str, lat: float, lon: float) -> dict:
    key = (round(lat, 1), round(lon, 1))
    with _met_cache_lock:
        cached = _met_cache.get(key)
        if cached and monotonic() - cached[0] < MET_CACHE_TTL_SECONDS:
            return copy.deepcopy(cached[1])
    params = urllib.parse.urlencode({"lat": key[0], "lon": key[1]})
    data = _get_json(
        f"https://api.met.no/weatherapi/locationforecast/2.0/compact?{params}",
        provider=provider,
    )
    forecast = _met_forecast(data)
    if not forecast["times"]:
        raise UpstreamError(
            f"{provider} returned an unexpected response", provider=provider
        )
    with _met_cache_lock:
        _met_cache[key] = (monotonic(), copy.deepcopy(forecast))
    return forecast


def _met_weather(provider: str, points: list[dict]) -> list[dict]:
    # One call per distinct grid cell, a few at a time.
    cells = sorted({(round(p["lat"], 1), round(p["lon"], 1)) for p in points})
    with ThreadPoolExecutor(max_workers=5) as pool:
        fetched = dict(zip(cells, pool.map(
            lambda cell: _met_point_weather(provider, cell[0], cell[1]), cells
        )))
    return [
        copy.deepcopy(fetched[(round(p["lat"], 1), round(p["lon"], 1))])
        for p in points
    ]


def fetch_hourly_weather(points: list[dict]) -> list[dict]:
    """Hourly forecast for many points, trying each weather provider.

    Returns one internal-shape forecast per point (see above).
    """
    errors = []
    for provider in _available(WEATHER_PROVIDERS):
        try:
            if provider == WEATHER_PROVIDERS[0]:
                return _open_meteo_weather(provider, points)
            return _met_weather(provider, points)
        except UpstreamError as exc:
            errors.append(str(exc))
            _cool_down(provider)
    raise UpstreamError("All weather services failed: " + "; ".join(errors))
