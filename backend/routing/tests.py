from django.test import SimpleTestCase

from .geo import haversine_miles, sample_checkpoints
from .risk import Risk, classify, mm_to_inches, rain_risk, recommendation_key, snow_risk, wind_risk


class RiskThresholdTests(SimpleTestCase):
    def test_wind_bands(self):
        self.assertEqual(wind_risk(24.9), Risk.LOW)
        self.assertEqual(wind_risk(25), Risk.MODERATE)
        self.assertEqual(wind_risk(35), Risk.HIGH)
        self.assertEqual(wind_risk(45), Risk.SEVERE)
        self.assertEqual(wind_risk(55), Risk.NO_TRAVEL)

    def test_rain_bands(self):
        self.assertEqual(rain_risk(0.09), Risk.LOW)
        self.assertEqual(rain_risk(0.10), Risk.MODERATE)
        self.assertEqual(rain_risk(0.25), Risk.HIGH)
        self.assertEqual(rain_risk(0.50), Risk.SEVERE)
        self.assertEqual(rain_risk(1.00), Risk.SEVERE)
        self.assertEqual(rain_risk(1.01), Risk.NO_TRAVEL)

    def test_snow_bands(self):
        self.assertEqual(snow_risk(0.4), Risk.LOW)
        self.assertEqual(snow_risk(0.5), Risk.MODERATE)
        self.assertEqual(snow_risk(1.0), Risk.HIGH)
        self.assertEqual(snow_risk(2.0), Risk.SEVERE)
        self.assertEqual(snow_risk(3.0), Risk.SEVERE)
        self.assertEqual(snow_risk(3.1), Risk.NO_TRAVEL)

    def test_worst_hazard_wins(self):
        self.assertEqual(classify(10, 0.6, 0, 10_000), Risk.SEVERE)
        self.assertEqual(classify(10, 0, 0, 10_000), Risk.LOW)


class LoadRuleTests(SimpleTestCase):
    def test_55_mph_no_travel_any_load(self):
        self.assertEqual(classify(55, 0, 0, 0), Risk.NO_TRAVEL)
        self.assertEqual(classify(70, 0, 0, 5_000), Risk.NO_TRAVEL)

    def test_heavy_load_45_to_54_no_travel(self):
        self.assertEqual(classify(50, 0, 0, 30_001), Risk.NO_TRAVEL)
        self.assertEqual(classify(50, 0, 0, 30_000), Risk.SEVERE)

    def test_very_heavy_load_35_to_44_severe(self):
        self.assertEqual(classify(40, 0, 0, 40_001), Risk.SEVERE)
        self.assertEqual(classify(40, 0, 0, 40_000), Risk.HIGH)


class RecommendationTests(SimpleTestCase):
    def _summary(self, severe=0, no_travel=0, high=0, avg=0.0, duration=3600):
        return {"severe_miles": severe, "no_travel_miles": no_travel,
                "high_miles": high, "average_risk": avg, "duration_seconds": duration}

    def test_severe_miles_beat_speed(self):
        safe_slow = self._summary(severe=0, duration=7200)
        risky_fast = self._summary(severe=25, duration=1800)
        self.assertLess(recommendation_key(safe_slow), recommendation_key(risky_fast))

    def test_no_travel_counts_with_severe(self):
        a = self._summary(no_travel=10)
        b = self._summary(severe=5)
        self.assertLess(recommendation_key(b), recommendation_key(a))

    def test_tie_breaks_high_then_average_then_time(self):
        a = self._summary(high=0, avg=2.0, duration=7200)
        b = self._summary(high=25, avg=0.1, duration=1800)
        self.assertLess(recommendation_key(a), recommendation_key(b))
        c = self._summary(avg=1.0, duration=7200)
        d = self._summary(avg=1.5, duration=1800)
        self.assertLess(recommendation_key(c), recommendation_key(d))


class GeoTests(SimpleTestCase):
    def test_haversine_dallas_to_houston(self):
        miles = haversine_miles((32.7767, -96.7970), (29.7604, -95.3698))
        self.assertTrue(215 < miles < 235)

    def test_sampling_spacing_and_destination(self):
        # Roughly 100 miles due north.
        coords = [(30.0, -95.0), (31.45, -95.0)]
        checkpoints = sample_checkpoints(coords, 25)
        distances = [c["distance_miles"] for c in checkpoints]
        self.assertEqual(distances[:4], [0.0, 25.0, 50.0, 75.0])
        self.assertAlmostEqual(checkpoints[-1]["lat"], 31.45, places=6)

    def test_mm_to_inches(self):
        self.assertAlmostEqual(mm_to_inches(25.4), 1.0)


import io
import json
import urllib.error
from email.message import Message
from unittest.mock import patch

from . import clients, planner


def _http_error(code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("https://example.test", code, "error", headers, None)


class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class PresetGeocodeTests(SimpleTestCase):
    def test_preset_city_needs_no_network(self):
        with patch("routing.clients.urllib.request.urlopen") as urlopen:
            place = clients.geocode("Dallas, TX")
        urlopen.assert_not_called()
        self.assertEqual(place, {"name": "Dallas, TX", "lat": 32.7767, "lon": -96.7970})

    def test_preset_matching_is_forgiving(self):
        for query in ("dallas", "DALLAS, tx", "St Louis MO", "st. louis, mo"):
            with patch("routing.clients.urllib.request.urlopen") as urlopen:
                place = clients.geocode(query)
            urlopen.assert_not_called()
            self.assertIn("lat", place)

    def test_unknown_place_uses_nominatim_once_then_cache(self):
        clients._geocode_cache.clear()
        payload = [{"display_name": "Waco, TX", "lat": "31.5493", "lon": "-97.1467"}]
        with patch("routing.clients.urllib.request.urlopen",
                   return_value=_FakeResponse(payload)) as urlopen:
            first = clients.geocode("Waco, TX")
            second = clients.geocode("waco tx")
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(first, second)
        self.assertAlmostEqual(first["lat"], 31.5493)


class RetryTests(SimpleTestCase):
    def test_429_then_success(self):
        responses = [_http_error(429), _FakeResponse({"ok": True})]
        with patch("routing.clients.urllib.request.urlopen", side_effect=responses) as urlopen, \
                patch("routing.clients.sleep") as sleep:
            self.assertEqual(clients._get_json("https://example.test"), {"ok": True})
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(0.5)

    def test_retry_after_is_honoured_and_capped(self):
        responses = [_http_error(503, retry_after=60), _FakeResponse({"ok": True})]
        with patch("routing.clients.urllib.request.urlopen", side_effect=responses), \
                patch("routing.clients.sleep") as sleep:
            clients._get_json("https://example.test")
        sleep.assert_called_once_with(clients.MAX_RETRY_AFTER_SECONDS)

    def test_gives_up_after_retries(self):
        with patch("routing.clients.urllib.request.urlopen",
                   side_effect=_http_error(429)) as urlopen, \
                patch("routing.clients.sleep") as sleep:
            with self.assertRaises(clients.UpstreamError):
                clients._get_json("https://example.test")
        self.assertEqual(urlopen.call_count, clients.MAX_RETRIES + 1)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.5])

    def test_client_error_not_retried(self):
        with patch("routing.clients.urllib.request.urlopen",
                   side_effect=_http_error(404)) as urlopen, \
                patch("routing.clients.sleep") as sleep:
            with self.assertRaises(clients.UpstreamError):
                clients._get_json("https://example.test")
        urlopen.assert_called_once()
        sleep.assert_not_called()


class PlanCacheTests(SimpleTestCase):
    def setUp(self):
        planner._plan_cache.clear()

    def test_repeat_plan_served_from_cache(self):
        route = {
            "distance": 380_000, "duration": 14_400,
            "geometry": {"coordinates": [[-96.7970, 32.7767], [-95.3698, 29.7604]]},
        }
        forecast = {"times": [], "wind_mph": [], "rain_in_hr": [], "snow_in_hr": []}
        with patch("routing.planner._three_routes", return_value=[dict(route)]) as routes, \
                patch("routing.planner.clients.fetch_hourly_weather",
                      side_effect=lambda points, **kwargs: [dict(forecast) for _ in points]) as weather:
            first = planner.plan_trip("Dallas, TX", "Houston, TX",
                                      "2026-12-29T14:00:00Z", 35_000, 25)
            # Same trip within the same departure hour: no new upstream calls.
            second = planner.plan_trip("dallas, tx", "Houston, TX",
                                       "2026-12-29T14:45:00Z", 35_000, 25)
        routes.assert_called_once()
        weather.assert_called_once()
        self.assertEqual(first["recommended_route_id"], second["recommended_route_id"])


def _encode_polyline6(coords):
    """Encode [[lon, lat], ...] the way Valhalla shapes are encoded."""
    out, prev_lat, prev_lon = [], 0, 0
    for lon, lat in coords:
        for value, prev in ((round(lat * 1e6), prev_lat), (round(lon * 1e6), prev_lon)):
            delta = value - prev
            encoded = ~(delta << 1) if delta < 0 else delta << 1
            while encoded >= 0x20:
                out.append(chr((0x20 | (encoded & 0x1F)) + 63))
                encoded >>= 5
            out.append(chr(encoded + 63))
        prev_lat, prev_lon = round(lat * 1e6), round(lon * 1e6)
    return "".join(out)


class ProviderErrorTests(SimpleTestCase):
    def setUp(self):
        clients._provider_cooldowns.clear()

    def test_error_names_provider_and_rate_limit(self):
        with patch("routing.clients.urllib.request.urlopen",
                   side_effect=_http_error(429)), \
                patch("routing.clients.sleep"):
            with self.assertRaises(clients.UpstreamError) as ctx:
                clients._get_json("https://example.test",
                                  provider="Routing service (OSRM)")
        self.assertIn("Routing service (OSRM)", str(ctx.exception))
        self.assertIn("rate-limited (HTTP 429)", str(ctx.exception))


class RoutingFallbackTests(SimpleTestCase):
    ORIGIN = {"name": "Dallas, TX", "lat": 32.7767, "lon": -96.7970}
    DESTINATION = {"name": "Houston, TX", "lat": 29.7604, "lon": -95.3698}
    OSRM_ROUTE = {
        "distance": 383_462, "duration": 15_191,
        "geometry": {"coordinates": [[-96.797, 32.7767], [-95.3698, 29.7604]]},
    }

    def setUp(self):
        clients._provider_cooldowns.clear()

    def test_osrm_failure_falls_back_to_osrm_de(self):
        def fake_get_json(url, provider=None, **kwargs):
            if "router.project-osrm.org" in url:
                raise clients.UpstreamError(
                    "Routing service (OSRM) is rate-limited (HTTP 429)")
            return {"code": "Ok", "routes": [dict(self.OSRM_ROUTE)]}

        with patch("routing.clients._get_json", side_effect=fake_get_json) as get_json:
            routes = clients.fetch_routes(self.ORIGIN, self.DESTINATION)
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0]["distance"], 383_462)
        hosts = [call.args[0] for call in get_json.call_args_list]
        self.assertIn("router.project-osrm.org", hosts[0])
        self.assertIn("routing.openstreetmap.de", hosts[1])

    def test_both_osrm_hosts_fail_falls_back_to_valhalla(self):
        coords = [[-96.797, 32.7767], [-96.0, 31.5], [-95.3698, 29.7604]]
        valhalla = {
            "trip": {"summary": {"length": 383.5, "time": 13_092},
                     "legs": [{"shape": _encode_polyline6(coords)}]},
            "alternates": [
                {"trip": {"summary": {"length": 434.8, "time": 15_422},
                          "legs": [{"shape": _encode_polyline6(coords)}]}},
            ],
        }

        def fake_get_json(url, provider=None, **kwargs):
            if "valhalla" in url:
                return valhalla
            raise clients.UpstreamError(f"{provider} is rate-limited (HTTP 429)")

        with patch("routing.clients._get_json", side_effect=fake_get_json):
            routes = clients.fetch_routes(self.ORIGIN, self.DESTINATION)
        self.assertEqual(len(routes), 2)
        self.assertAlmostEqual(routes[0]["distance"], 383_500)
        self.assertEqual(routes[0]["duration"], 13_092)
        self.assertEqual(routes[0]["geometry"]["coordinates"][0], [-96.797, 32.7767])
        self.assertEqual(routes[0]["geometry"]["coordinates"][-1], [-95.3698, 29.7604])

    def test_all_routing_providers_fail_names_each(self):
        def fake_get_json(url, provider=None, **kwargs):
            raise clients.UpstreamError(f"{provider} is rate-limited (HTTP 429)")

        with patch("routing.clients._get_json", side_effect=fake_get_json):
            with self.assertRaises(clients.UpstreamError) as ctx:
                clients.fetch_routes(self.ORIGIN, self.DESTINATION)
        message = str(ctx.exception)
        for provider in clients.ROUTING_PROVIDERS:
            self.assertIn(provider, message)

    def test_failed_provider_is_skipped_on_cooldown(self):
        def fake_get_json(url, provider=None, **kwargs):
            if "router.project-osrm.org" in url:
                raise clients.UpstreamError("rate-limited")
            return {"code": "Ok", "routes": [dict(self.OSRM_ROUTE)]}

        with patch("routing.clients._get_json", side_effect=fake_get_json) as get_json:
            clients.fetch_routes(self.ORIGIN, self.DESTINATION)
            get_json.reset_mock()
            clients.fetch_routes(self.ORIGIN, self.DESTINATION)
        hosts = [call.args[0] for call in get_json.call_args_list]
        self.assertEqual(len(hosts), 1)
        self.assertIn("routing.openstreetmap.de", hosts[0])


class WeatherFallbackTests(SimpleTestCase):
    def setUp(self):
        clients._provider_cooldowns.clear()
        clients._met_cache.clear()

    def _met_payload(self, symbol="rain", precip_mm=2.54, wind_ms=10.0, temp=15.0):
        return {"properties": {"timeseries": [
            {"time": "2026-12-29T14:00:00Z", "data": {
                "instant": {"details": {"wind_speed": wind_ms,
                                        "air_temperature": temp}},
                "next_1_hours": {"summary": {"symbol_code": symbol},
                                 "details": {"precipitation_amount": precip_mm}},
            }},
            {"time": "2026-12-29T15:00:00Z", "data": {
                "instant": {"details": {"wind_speed": 5.0,
                                        "air_temperature": temp}},
                "next_6_hours": {"summary": {"symbol_code": symbol},
                                 "details": {"precipitation_amount": 0.0}},
            }},
            {"time": "2026-12-29T21:00:00Z", "data": {
                "instant": {"details": {"wind_speed": 5.0,
                                        "air_temperature": temp}},
            }},
        ]}}

    def test_open_meteo_failure_falls_back_to_met_norway(self):
        points = [{"lat": 32.7767, "lon": -96.7970},
                  {"lat": 32.81, "lon": -96.75}]  # same 0.1-degree cell

        def fake_get_json(url, provider=None, **kwargs):
            if "open-meteo" in url:
                raise clients.UpstreamError(
                    "Weather service (Open-Meteo) is rate-limited (HTTP 429)")
            return self._met_payload()

        with patch("routing.clients._get_json", side_effect=fake_get_json) as get_json:
            forecasts = clients.fetch_hourly_weather(points)
        met_calls = [c for c in get_json.call_args_list if "api.met.no" in c.args[0]]
        self.assertEqual(len(met_calls), 1)  # shared grid cell, one call
        self.assertEqual(len(forecasts), 2)
        first = forecasts[0]
        self.assertEqual(first["times"][0], "2026-12-29T14:00")
        self.assertAlmostEqual(first["wind_mph"][0], 22.37, places=1)  # 10 m/s
        self.assertAlmostEqual(first["rain_in_hr"][0], 0.1, places=3)  # 2.54 mm
        self.assertEqual(first["snow_in_hr"][0], 0.0)
        # The 6-hourly entry is held forward to fill the hourly series.
        self.assertIn("2026-12-29T20:00", first["times"])

    def test_met_snow_symbol_maps_to_snowfall(self):
        forecast = clients._met_forecast(
            self._met_payload(symbol="heavysnow", precip_mm=12.7, temp=-2.0))
        self.assertAlmostEqual(forecast["snow_in_hr"][0], 0.5, places=3)
        self.assertEqual(forecast["rain_in_hr"][0], 0.0)

    def test_all_weather_providers_fail_names_each(self):
        def fake_get_json(url, provider=None, **kwargs):
            raise clients.UpstreamError(f"{provider} is rate-limited (HTTP 429)")

        with patch("routing.clients._get_json", side_effect=fake_get_json):
            with self.assertRaises(clients.UpstreamError) as ctx:
                clients.fetch_hourly_weather([{"lat": 32.7767, "lon": -96.7970}])
        for provider in clients.WEATHER_PROVIDERS:
            self.assertIn(provider, str(ctx.exception))


class StalePlanTests(SimpleTestCase):
    def setUp(self):
        planner._plan_cache.clear()

    def test_stale_plan_served_with_warning_when_upstream_fails(self):
        route = {
            "distance": 380_000, "duration": 14_400,
            "geometry": {"coordinates": [[-96.7970, 32.7767], [-95.3698, 29.7604]]},
        }
        forecast = {"times": [], "wind_mph": [], "rain_in_hr": [], "snow_in_hr": []}
        with patch("routing.planner._three_routes", return_value=[dict(route)]), \
                patch("routing.planner.clients.fetch_hourly_weather",
                      side_effect=lambda points, **kwargs: [dict(forecast) for _ in points]):
            planner.plan_trip("Dallas, TX", "Houston, TX",
                              "2026-12-29T14:00:00Z", 35_000, 25)
        # A later departure hour misses the fresh cache, and now every
        # provider is failing: the earlier plan comes back with a warning.
        with patch("routing.planner._three_routes",
                   side_effect=clients.UpstreamError("All routing services failed")):
            stale = planner.plan_trip("Dallas, TX", "Houston, TX",
                                      "2026-12-30T09:00:00Z", 35_000, 25)
        self.assertEqual(stale["departure"], "2026-12-29T14:00:00+00:00")
        self.assertTrue(any("cached plan" in w for w in stale["warnings"]))

    def test_upstream_failure_without_cache_still_raises(self):
        with patch("routing.planner._three_routes",
                   side_effect=clients.UpstreamError("All routing services failed")):
            with self.assertRaises(clients.UpstreamError):
                planner.plan_trip("Dallas, TX", "Houston, TX",
                                  "2026-12-29T14:00:00Z", 35_000, 25)


class WeatherDedupeTests(SimpleTestCase):
    def setUp(self):
        clients._provider_cooldowns.clear()

    def test_nearby_points_share_a_grid_cell(self):
        points = [
            {"lat": 32.7767, "lon": -96.7970},
            {"lat": 32.81, "lon": -96.75},    # same 0.1-degree cell as above
            {"lat": 35.0, "lon": -95.0},      # a different cell
            {"lat": 32.79, "lon": -96.79},    # same cell again
        ]
        unique, indexes = clients._dedupe_points(points)
        self.assertEqual(len(unique), 2)
        self.assertEqual(indexes, [0, 0, 1, 0])

    def test_fetch_dedupes_before_calling_open_meteo(self):
        # 30 checkpoints along two overlapping routes: only a handful of
        # distinct grid cells, so the weather call must not carry 30 points.
        points = [{"lat": 32.7 + (i % 3) * 0.01, "lon": -96.8 + (i % 3) * 0.01}
                  for i in range(30)]

        def fake_get_json(url, provider=None, **kwargs):
            count = url.split("latitude=")[1].split("&")[0].count("%2C") + 1
            entry = {"hourly": {"time": ["2026-12-29T14:00"],
                                "wind_speed_10m": [5.0], "rain": [0.0],
                                "snowfall": [0.0]}}
            return [dict(entry) for _ in range(count)]

        with patch("routing.clients._get_json", side_effect=fake_get_json) as get_json:
            forecasts = clients.fetch_hourly_weather(points)
        self.assertEqual(len(forecasts), 30)
        # One chunk, and it carried the deduplicated points, not all 30.
        self.assertEqual(get_json.call_count, 1)
        url = get_json.call_args.args[0]
        self.assertLess(url.split("latitude=")[1].split("&")[0].count("%2C") + 1, 30)
        # Duplicates share one forecast object (planner caches on identity).
        self.assertIs(forecasts[0], forecasts[3])

    def test_open_meteo_chunks_run_in_parallel(self):
        points = [{"lat": 30.0 + i * 0.2, "lon": -95.0} for i in range(120)]

        def fake_get_json(url, provider=None, **kwargs):
            count = url.split("latitude=")[1].split("&")[0].count("%2C") + 1
            entry = {"hourly": {"time": [], "wind_speed_10m": [],
                                "rain": [], "snowfall": []}}
            return [dict(entry) for _ in range(count)]

        with patch("routing.clients._get_json", side_effect=fake_get_json) as get_json:
            forecasts = clients.fetch_hourly_weather(points)
        self.assertEqual(len(forecasts), 120)
        self.assertEqual(get_json.call_count, 3)  # 50 + 50 + 20


class DeadlineTests(SimpleTestCase):
    def setUp(self):
        clients._provider_cooldowns.clear()

    def test_expired_deadline_makes_no_request(self):
        from time import monotonic
        with patch("routing.clients.urllib.request.urlopen") as urlopen:
            with self.assertRaises(clients.UpstreamError) as ctx:
                clients._get_json("https://example.test",
                                  provider="Routing service (OSRM)",
                                  deadline=monotonic() - 1)
        urlopen.assert_not_called()
        self.assertIn("timed out", str(ctx.exception))

    def test_attempt_timeout_shrinks_to_remaining_budget(self):
        from time import monotonic
        with patch("routing.clients.urllib.request.urlopen",
                   return_value=_FakeResponse({"ok": True})) as urlopen:
            clients._get_json("https://example.test", deadline=monotonic() + 3)
        self.assertLessEqual(urlopen.call_args.kwargs["timeout"], 3)
        self.assertGreater(urlopen.call_args.kwargs["timeout"], 0)

    def test_no_retry_when_budget_cannot_cover_backoff(self):
        from time import monotonic
        with patch("routing.clients.urllib.request.urlopen",
                   side_effect=_http_error(429)) as urlopen, \
                patch("routing.clients.sleep") as sleep:
            with self.assertRaises(clients.UpstreamError):
                clients._get_json("https://example.test",
                                  deadline=monotonic() + 0.6)
        urlopen.assert_called_once()
        sleep.assert_not_called()

    def test_variants_skipped_when_deadline_is_nearly_spent(self):
        from time import monotonic
        route = {"distance": 1_500_000, "duration": 50_000,
                 "geometry": {"coordinates": [[-87.6, 41.9], [-96.8, 32.8]]}}
        with patch("routing.planner.clients.fetch_routes",
                   return_value=[dict(route), dict(route)]) as fetch:
            routes = planner._three_routes(
                {"lat": 41.9, "lon": -87.6}, {"lat": 32.8, "lon": -96.8},
                deadline=monotonic() + 1)
        # Two alternatives and no time for detours: answer with what we have
        # instead of stacking more upstream calls past the deadline.
        self.assertEqual(len(routes), 2)
        fetch.assert_called_once()

    def test_variants_fetched_in_parallel_and_deduped(self):
        main = {"distance": 1_500_000, "duration": 50_000,
                "geometry": {"coordinates": [[-87.6, 41.9], [-96.8, 32.8]]}}
        variant = {"distance": 1_600_000, "duration": 54_000,
                   "geometry": {"coordinates": [[-87.6, 41.9], [-96.8, 32.8]]}}
        calls = []

        def fake_fetch(origin, destination, via=None, deadline=None):
            calls.append(via)
            return [dict(main), dict(main)] if via is None else [dict(variant)]

        with patch("routing.planner.clients.fetch_routes", side_effect=fake_fetch):
            routes = planner._three_routes({"lat": 41.9, "lon": -87.6},
                                           {"lat": 32.8, "lon": -96.8})
        self.assertEqual(len(routes), 3)
        self.assertTrue(routes[2]["_variant"])
        # Needed one variant, so two attempts (one spare) were fired.
        self.assertEqual(len([c for c in calls if c is not None]), 2)


class GeometryDownsampleTests(SimpleTestCase):
    def test_long_geometry_is_thinned_keeping_ends(self):
        coords = [(30.0 + i * 0.001, -95.0) for i in range(10_000)]
        thinned = planner._downsample(coords)
        self.assertEqual(len(thinned), planner.MAX_GEOMETRY_POINTS)
        self.assertEqual(thinned[0], coords[0])
        self.assertEqual(thinned[-1], coords[-1])

    def test_short_geometry_unchanged(self):
        coords = [(30.0, -95.0), (31.0, -95.0)]
        self.assertEqual(planner._downsample(coords), coords)


class JsonErrorTests(SimpleTestCase):
    def test_unexpected_plan_failure_returns_json_502(self):
        from django.test import Client
        with patch("routing.views.plan_trip", side_effect=RuntimeError("boom")):
            response = Client().post(
                "/api/plan/",
                data=json.dumps({"origin": "Chicago, IL",
                                 "destination": "Dallas, TX",
                                 "departure": "2026-12-31T14:00:00Z",
                                 "load_lb": 35_000, "spacing_miles": 10}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 502)
        self.assertIn("error", response.json())

    def test_unexpected_geocode_failure_returns_json_502(self):
        from django.test import Client
        with patch("routing.views.clients.geocode", side_effect=RuntimeError("boom")):
            response = Client().get("/api/geocode/?q=Chicago")
        self.assertEqual(response.status_code, 502)
        self.assertIn("error", response.json())
