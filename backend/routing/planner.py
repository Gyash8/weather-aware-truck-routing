"""Route planning orchestration.

Pipeline: geocode -> routes (3 alternatives, provider fallback chain in
clients.py) -> sample checkpoints -> hourly weather for every checkpoint
of every route -> classify risk at each checkpoint's ETA -> summarise and
rank the routes.

Plans are cached for 30 minutes. If every upstream provider is failing
(e.g. rate-limited) and an earlier plan for the same trip exists, that
stale plan is served with a warning instead of an error.
"""
import copy
import threading
from datetime import datetime, timedelta, timezone
from time import monotonic

from . import clients
from .geo import METERS_PER_MILE, sample_checkpoints
from .risk import Risk, classify, recommendation_key

ROUTE_NAMES = ["Route A", "Route B", "Route C"]

# Repeat plans for the same trip are served from memory for a few minutes.
# That keeps double-clicks and page refreshes from re-hitting the free
# upstream APIs (which rate-limit by IP) for an identical answer.
PLAN_CACHE_TTL_SECONDS = 1800
_plan_cache: dict[tuple, tuple[float, dict]] = {}
_plan_cache_lock = threading.Lock()


def _plan_cache_key(origin_query, destination_query, departure, load_lb, spacing_miles):
    return (
        origin_query.strip().lower(),
        destination_query.strip().lower(),
        departure.strftime("%Y-%m-%dT%H"),  # weather is hourly anyway
        float(load_lb),
        float(spacing_miles),
    )


def _parse_departure(value: str) -> datetime:
    """Parse an ISO datetime; treat a naive value as UTC."""
    try:
        departure = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("departure must be an ISO date/time.") from exc
    if departure.tzinfo is None:
        departure = departure.replace(tzinfo=timezone.utc)
    return departure.astimezone(timezone.utc)


def _offset_waypoint(origin: dict, destination: dict, fraction: float, offset_deg: float):
    """A point beside the straight line, used to force a route variant when
    OSRM returns fewer than three alternatives."""
    lat = origin["lat"] + (destination["lat"] - origin["lat"]) * fraction
    lon = origin["lon"] + (destination["lon"] - origin["lon"]) * fraction
    # Perpendicular offset in the lat/lon plane (good enough for a detour hint).
    dlat = destination["lat"] - origin["lat"]
    dlon = destination["lon"] - origin["lon"]
    length = max((dlat ** 2 + dlon ** 2) ** 0.5, 1e-6)
    return {"lat": lat - dlon / length * offset_deg, "lon": lon + dlat / length * offset_deg}


def _three_routes(origin: dict, destination: dict) -> list[dict]:
    routes = clients.fetch_routes(origin, destination)
    # OSRM sometimes returns only 1-2 alternatives. Top up with detours via
    # offset waypoints so the driver always compares three options; those
    # routes are labelled as variants in the response.
    attempts = [(0.5, 0.35), (0.5, -0.35), (0.35, 0.6), (0.65, -0.6)]
    seen = {round(r["distance"]) for r in routes}
    for fraction, offset in attempts:
        if len(routes) >= 3:
            break
        try:
            variant = clients.fetch_routes(
                origin, destination, via=_offset_waypoint(origin, destination, fraction, offset)
            )[0]
        except clients.UpstreamError:
            continue
        if round(variant["distance"]) not in seen:
            variant["_variant"] = True
            routes.append(variant)
            seen.add(round(variant["distance"]))
    return routes[:3]


def _weather_at(forecast: dict, moment: datetime) -> tuple[float, float, float]:
    """Wind/rain/snow at the forecast hour nearest to ``moment``."""
    times = forecast["times"]
    if not times:
        return 0.0, 0.0, 0.0
    target = moment.strftime("%Y-%m-%dT%H:00")
    try:
        index = times.index(target)
    except ValueError:
        # Clamp to the available forecast window.
        index = 0 if target < times[0] else len(times) - 1

    def value(key):
        series = forecast[key]
        return float(series[index]) if index < len(series) and series[index] is not None else 0.0

    return value("wind_mph"), value("rain_in_hr"), value("snow_in_hr")


def _summarise(checkpoints: list[dict], spacing: float, duration: float, distance_m: float):
    """Miles spent in each risk band. Each checkpoint represents the stretch
    of road around it, so band miles are spacing-weighted counts, capped so
    the bands never add up to more than the route length."""
    total_miles = distance_m / METERS_PER_MILE
    miles = {risk: 0.0 for risk in Risk}
    for checkpoint in checkpoints:
        miles[Risk(checkpoint["risk"])] += spacing
    scale = min(1.0, total_miles / sum(miles.values())) if sum(miles.values()) else 1.0
    return {
        "distance_miles": round(total_miles, 1),
        "duration_seconds": duration,
        "severe_miles": round(miles[Risk.SEVERE] * scale, 1),
        "no_travel_miles": round(miles[Risk.NO_TRAVEL] * scale, 1),
        "high_miles": round(miles[Risk.HIGH] * scale, 1),
        "average_risk": round(
            sum(c["risk"] for c in checkpoints) / max(len(checkpoints), 1), 2
        ),
        "worst_risk": max((c["risk"] for c in checkpoints), default=0),
    }


def _stale_plan(origin_query, destination_query, load_lb, spacing_miles):
    """Most recent cached plan for this trip, whatever its departure hour,
    or None. Used when live providers are failing: a slightly old forecast
    beats an error page."""
    prefix = (
        origin_query.strip().lower(),
        destination_query.strip().lower(),
    )
    suffix = (float(load_lb), float(spacing_miles))
    with _plan_cache_lock:
        candidates = [
            (stored_at, result)
            for key, (stored_at, result) in _plan_cache.items()
            if key[:2] == prefix and key[3:] == suffix
        ]
    if not candidates:
        return None
    return copy.deepcopy(max(candidates, key=lambda item: item[0])[1])


def plan_trip(origin_query: str, destination_query: str, departure_iso: str,
              load_lb: float, spacing_miles: float) -> dict:
    departure = _parse_departure(departure_iso)
    cache_key = _plan_cache_key(
        origin_query, destination_query, departure, load_lb, spacing_miles
    )
    with _plan_cache_lock:
        cached = _plan_cache.get(cache_key)
        if cached and monotonic() - cached[0] < PLAN_CACHE_TTL_SECONDS:
            return copy.deepcopy(cached[1])

    try:
        result = _build_plan(
            origin_query, destination_query, departure, load_lb, spacing_miles
        )
    except clients.UpstreamError:
        stale = _stale_plan(origin_query, destination_query, load_lb, spacing_miles)
        if stale is None:
            raise
        stale.setdefault("warnings", []).append(
            "Live routing/weather services are unavailable right now, so this "
            "is the most recent cached plan for this trip; its forecast may "
            "be out of date."
        )
        return stale
    with _plan_cache_lock:
        _plan_cache[cache_key] = (monotonic(), copy.deepcopy(result))
    return result


def _build_plan(origin_query, destination_query, departure, load_lb, spacing_miles):
    origin = clients.geocode(origin_query)
    destination = clients.geocode(destination_query)
    raw_routes = _three_routes(origin, destination)

    # Sample checkpoints for every route first, then fetch all weather in a
    # single batched call instead of one request per checkpoint.
    prepared = []
    all_points: list[dict] = []
    for raw in raw_routes:
        coords = [(lat, lon) for lon, lat in raw["geometry"]["coordinates"]]
        checkpoints = sample_checkpoints(coords, spacing_miles)
        prepared.append((raw, coords, checkpoints))
        all_points.extend(checkpoints)
    forecasts = clients.fetch_hourly_weather(all_points)

    routes = []
    cursor = 0
    for index, (raw, coords, checkpoints) in enumerate(prepared):
        duration = raw["duration"]
        total_miles = raw["distance"] / METERS_PER_MILE
        enriched = []
        for checkpoint in checkpoints:
            forecast = forecasts[cursor]
            cursor += 1
            # ETA assumes steady progress: time share = distance share.
            share = checkpoint["distance_miles"] / total_miles if total_miles else 0
            eta = departure + timedelta(seconds=duration * share)
            wind, rain, snow = _weather_at(forecast, eta)
            risk = classify(wind, rain, snow, load_lb)
            # Hourly risk for the 0-48h heatmap slider, from departure time.
            hourly_risk = []
            for hour in range(49):
                w, r, s = _weather_at(forecast, departure + timedelta(hours=hour))
                hourly_risk.append(int(classify(w, r, s, load_lb)))
            enriched.append({
                **checkpoint,
                "eta": eta.isoformat(),
                "wind_mph": round(wind, 1),
                "rain_in_hr": round(rain, 3),
                "snow_in_hr": round(snow, 3),
                "risk": int(risk),
                "risk_label": risk.label,
                "hourly_risk": hourly_risk,
            })
        summary = _summarise(enriched, spacing_miles, duration, raw["distance"])
        routes.append({
            "id": index,
            "name": ROUTE_NAMES[index] if index < len(ROUTE_NAMES) else f"Route {index + 1}",
            "variant": bool(raw.get("_variant")),
            "geometry": [[lat, lon] for lat, lon in coords],
            "checkpoints": enriched,
            "summary": summary,
        })

    ranked = sorted(routes, key=lambda r: recommendation_key(r["summary"]))
    recommended = ranked[0]
    best = recommended["summary"]
    reason = (
        f"{recommended['name']} has the fewest severe/no-travel miles "
        f"({best['severe_miles'] + best['no_travel_miles']:.0f} mi), then fewest high-risk "
        f"miles ({best['high_miles']:.0f} mi), average risk {best['average_risk']:.2f} and "
        f"a drive time of {best['duration_seconds'] / 3600:.1f} hours."
    )
    warnings = []
    if any(r["summary"]["no_travel_miles"] > 0 for r in routes):
        warnings.append("At least one route crosses a No Travel weather band at the planned load.")
    if load_lb > 40_000:
        warnings.append("Heavy load: 35-44 mph winds are treated as Severe above 40,000 lb.")
    elif load_lb > 30_000:
        warnings.append("Load above 30,000 lb: 45-54 mph winds become No Travel.")

    result = {
        "origin": origin,
        "destination": destination,
        "departure": departure.isoformat(),
        "load_lb": load_lb,
        "spacing_miles": spacing_miles,
        "routes": routes,
        "recommended_route_id": recommended["id"],
        "recommendation_reason": reason,
        "warnings": warnings,
    }
    return result
