"""Weather risk classification.

Implements the exact thresholds from the assessment brief. Keeping this in a
pure module (no Django, no network) makes the rules easy to unit-test.
"""
from enum import IntEnum


class Risk(IntEnum):
    LOW = 0
    MODERATE = 1
    HIGH = 2
    SEVERE = 3
    NO_TRAVEL = 4

    @property
    def label(self) -> str:
        return {
            Risk.LOW: "Low",
            Risk.MODERATE: "Moderate",
            Risk.HIGH: "High",
            Risk.SEVERE: "Severe",
            Risk.NO_TRAVEL: "No Travel",
        }[self]


def _band(value: float, cuts: tuple[float, float, float, float]) -> Risk:
    """Map a measurement to a risk band using ascending cut points."""
    if value < cuts[0]:
        return Risk.LOW
    if value < cuts[1]:
        return Risk.MODERATE
    if value < cuts[2]:
        return Risk.HIGH
    if value < cuts[3]:
        return Risk.SEVERE
    return Risk.NO_TRAVEL


def wind_risk(wind_mph: float) -> Risk:
    # Low <25, Moderate 25-34, High 35-44, Severe 45-54, No Travel >=55
    return _band(wind_mph, (25, 35, 45, 55))


def rain_risk(rain_in_per_hr: float) -> Risk:
    # Low <0.10, Moderate 0.10-0.25, High 0.25-0.50, Severe 0.50-1.00, No >1.00
    if rain_in_per_hr > 1.00:
        return Risk.NO_TRAVEL
    return _band(rain_in_per_hr, (0.10, 0.25, 0.50, 1.00 + 1e-9))


def snow_risk(snow_in_per_hr: float) -> Risk:
    # Low <0.5, Moderate 0.5-1.0, High 1.0-2.0, Severe 2.0-3.0, No >3.0
    if snow_in_per_hr > 3.0:
        return Risk.NO_TRAVEL
    return _band(snow_in_per_hr, (0.5, 1.0, 2.0, 3.0 + 1e-9))


def classify(wind_mph: float, rain_in_hr: float, snow_in_hr: float,
             load_lb: float) -> Risk:
    """Overall checkpoint risk: worst of the three hazards, then load rules."""
    risk = max(wind_risk(wind_mph), rain_risk(rain_in_hr), snow_risk(snow_in_hr))

    # Load rules from the brief.
    if wind_mph >= 55:
        return Risk.NO_TRAVEL
    if 45 <= wind_mph < 55 and load_lb > 30_000:
        return Risk.NO_TRAVEL
    if 35 <= wind_mph < 45 and load_lb > 40_000:
        risk = max(risk, Risk.SEVERE)
    return risk


def mm_to_inches(mm: float) -> float:
    return mm / 25.4


def recommendation_key(summary: dict) -> tuple:
    """Sort key implementing the brief's recommendation order.

    1. Fewest Severe miles (No Travel miles count here too - they are worse
       than Severe, so a route must never win by hiding them in a separate
       bucket), 2. fewest High miles, 3. lowest average risk,
    4. shortest travel time.
    """
    return (
        summary["severe_miles"] + summary["no_travel_miles"],
        summary["high_miles"],
        summary["average_risk"],
        summary["duration_seconds"],
    )
