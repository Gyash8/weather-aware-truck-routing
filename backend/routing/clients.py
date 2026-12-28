"""Clients for the free, key-less APIs used by the planner.

- Nominatim (OpenStreetMap) for geocoding place names.
- OSRM public router for driving routes with alternatives.
- Open-Meteo for hourly weather forecasts.

Only the standard library is used, so the backend has a single dependency
(Django itself).
"""
import json
import urllib.parse
import urllib.request

USER_AGENT = "weather-truck-routing/1.0 (assessment project)"
TIMEOUT = 20


class UpstreamError(Exception):
    """Raised when an external API cannot be reached or returns no data."""


def _get_json(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # network, HTTP and JSON errors all land here
        raise UpstreamError(str(exc)) from exc


def geocode(query: str) -> dict:
    """Resolve a place name to {name, lat, lon} using Nominatim."""
    params = urllib.parse.urlencode({"q": query, "format": "json", "limit": 1})
    results = _get_json(f"https://nominatim.openstreetmap.org/search?{params}")
    if not results:
        raise UpstreamError(f"Could not find a place called '{query}'.")
    hit = results[0]
    return {"name": hit["display_name"], "lat": float(hit["lat"]), "lon": float(hit["lon"])}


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
