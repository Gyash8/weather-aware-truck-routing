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
        sleep.assert_called_once_with(1)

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
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 3])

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
                      side_effect=lambda points: [dict(forecast) for _ in points]) as weather:
            first = planner.plan_trip("Dallas, TX", "Houston, TX",
                                      "2026-12-29T14:00:00Z", 35_000, 25)
            # Same trip within the same departure hour: no new upstream calls.
            second = planner.plan_trip("dallas, tx", "Houston, TX",
                                       "2026-12-29T14:45:00Z", 35_000, 25)
        routes.assert_called_once()
        weather.assert_called_once()
        self.assertEqual(first["recommended_route_id"], second["recommended_route_id"])
