"""Small geometry helpers: distances and checkpoint sampling along a route."""
import math

EARTH_RADIUS_MILES = 3958.8
METERS_PER_MILE = 1609.344


def haversine_miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance between (lat, lon) pairs, in miles."""
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(math.sqrt(h))


def _interpolate(a, b, fraction):
    return (a[0] + (b[0] - a[0]) * fraction, a[1] + (b[1] - a[1]) * fraction)


def sample_checkpoints(coords: list[tuple[float, float]], spacing_miles: float):
    """Walk the polyline and drop a checkpoint every ``spacing_miles``.

    ``coords`` is a list of (lat, lon). Returns a list of dicts with the
    checkpoint position and its distance from the start. The destination is
    always included as the final checkpoint.
    """
    if len(coords) < 2:
        return [{"lat": coords[0][0], "lon": coords[0][1], "distance_miles": 0.0}] if coords else []

    checkpoints = [{"lat": coords[0][0], "lon": coords[0][1], "distance_miles": 0.0}]
    travelled = 0.0
    next_mark = spacing_miles

    for start, end in zip(coords, coords[1:]):
        segment = haversine_miles(start, end)
        while segment > 0 and travelled + segment >= next_mark:
            fraction = (next_mark - travelled) / segment
            lat, lon = _interpolate(start, end, fraction)
            checkpoints.append({"lat": lat, "lon": lon, "distance_miles": round(next_mark, 2)})
            next_mark += spacing_miles
        travelled += segment

    # Always finish at the destination so the last leg is represented.
    if checkpoints[-1]["distance_miles"] < travelled - 0.01:
        checkpoints.append({
            "lat": coords[-1][0], "lon": coords[-1][1],
            "distance_miles": round(travelled, 2),
        })
    return checkpoints
