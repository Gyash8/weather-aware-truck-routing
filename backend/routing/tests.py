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
