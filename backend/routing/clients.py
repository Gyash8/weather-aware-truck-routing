"""Clients for the free, key-less APIs used by the planner.

- Nominatim (OpenStreetMap) for geocoding place names.
- OSRM public router for driving routes with alternatives.
- Open-Meteo for hourly weather forecasts.

Only the standard library is used, so the backend has a single dependency
(Django itself).

The public Nominatim/OSRM servers rate-limit by IP, and shared hosting IPs
hit those limits often, so this module is defensive about upstream calls:
preset cities resolve locally with no network call, geocode results are
cached in memory, and transient failures (HTTP 429 / 5xx, connection
errors) are retried with backoff, honouring Retry-After when present.
"""
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from time import sleep

USER_AGENT = "weather-truck-routing/1.0 (assessment project)"
TIMEOUT = 20

# Retry policy for transient upstream failures.
MAX_RETRIES = 2                 # so up to 3 attempts in total
RETRY_BACKOFF_SECONDS = (1, 3)  # wait before retry 1, then retry 2
MAX_RETRY_AFTER_SECONDS = 5     # cap on a server-provided Retry-After

# The cities offered as presets in the UI. Resolving them locally keeps the
# common path off Nominatim entirely, which is the upstream most likely to
# rate-limit a shared hosting IP.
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
    """Raised when an external API cannot be reached or returns no data."""


def _retry_wait(exc: urllib.error.HTTPError, attempt: int) -> float:
    """Seconds to wait before the next attempt, honouring Retry-After."""
    retry_after = exc.headers.get("Retry-After") if exc.headers else None
    if retry_after:
        try:
            return min(max(float(retry_after), 0), MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass  # HTTP-date form: fall through to the default backoff
    return RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS) - 1)]


def _get_json(url: str):
    """GET JSON, retrying rate limits (429), server errors (5xx) and
    connection failures with backoff. Other HTTP errors fail immediately."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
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
            raise UpstreamError(str(exc)) from exc
    raise UpstreamError(str(last_error)) from last_error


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
    results = _get_json(f"https://nominatim.openstreetmap.org/search?{params}")
    if not results:
        raise UpstreamError(f"Could not find a place called '{query}'.")
    hit = results[0]
    place = {"name": hit["display_name"], "lat": float(hit["lat"]), "lon": float(hit["lon"])}
    with _geocode_cache_lock:
        _geocode_cache[key] = place
    return dict(place)


def fetch_routes(origin: dict, destination: dict, via: dict | None = None) -> list[dict]:
    """Driving routes from OSRM. Returns raw OSRM route objects."""
    points = [origin] + ([via] if via else []) + [destination]
    coords = ";".join(f"{p['lon']},{p['lat']}" for p in points)
    params = urllib.parse.urlencode({
        "alternatives": 3 if via is None else 0,
        "overview": "full",
        "geometries": "geojson",
    })
    data = _get_json(f"https://router.project-osrm.org/route/v1/driving/{coords}?{params}")
    if data.get("code") != "Ok" or not data.get("routes"):
        raise UpstreamError("Routing service could not find a driving route.")
    return data["routes"]


def fetch_hourly_weather(points: list[dict]) -> list[dict]:
    """Hourly forecast for many points in one Open-Meteo call.

    Returns one entry per point: parallel lists of ISO times (UTC), wind in
    mph, and rain / snowfall in inches per hour.
    """
    params = urllib.parse.urlencode({
        "latitude": ",".join(str(round(p["lat"], 4)) for p in points),
        "longitude": ",".join(str(round(p["lon"], 4)) for p in points),
        "hourly": "wind_speed_10m,rain,snowfall",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "timezone": "UTC",
        "forecast_days": 7,
    })
    data = _get_json(f"https://api.open-meteo.com/v1/forecast?{params}")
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
        raise UpstreamError("Weather service returned an unexpected response.")
    return forecasts
