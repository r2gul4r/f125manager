"""Weekend-only and current-race fuel projections. All masses are kilograms."""

from collections import Counter
from functools import lru_cache
from math import isfinite, sqrt
from statistics import mean, median, pstdev


def valid_rate(value):
    return value is not None and 0 < value < 10


@lru_cache(maxsize=256)
def rate_for(surface, fp_rate, fp_count, fp_sd, observations):
    """Do not let one fast, slow or missing lap replace a weekend estimate."""
    samples = [
        burn for _, kind, burn in observations if kind == surface and valid_rate(burn)
    ]
    n = len(samples)
    known = valid_rate(fp_rate)
    if n < 2:
        if not known:
            return None
        return fp_rate, max(0, fp_sd or 0), max(1, fp_count), "Race sim", n
    # Reduced influence of a single outlier, retaining real variability for
    # reserve sizing. Only pool like conditions on this branch of this race.
    ordered = sorted(samples)
    center = (
        mean(ordered[1:-1]) if n >= 5 else median(samples) if n == 3 else mean(samples)
    )
    prior_weight = min(2, max(1, fp_count)) if known else 0
    if prior_weight:
        # The practice run may differ in management and power deployment.
        # When race consumption moves outside its ordinary noise, favour
        # the car currently on track. Keep exposed counts as observed counts.
        if abs(center - fp_rate) > 2 * max(fp_sd or 0, pstdev(samples)):
            prior_weight = 0
        else:
            center = (center * n + fp_rate * prior_weight) / (n + prior_weight)
    sd = pstdev(samples)
    if prior_weight:
        sd = sqrt((n * sd**2 + prior_weight * (fp_sd or 0) ** 2) / (n + prior_weight))
    return (
        center,
        sd,
        n + prior_weight,
        "Race + sim" if prior_weight else "Race laps",
        n,
    )


def fuel_estimate(profiles, surfaces, start_x, car):
    """Forecast remaining burn from the fraction of each lap still to drive."""
    total = len(surfaces)
    start = min(total, max(0, start_x))
    remaining = total - start
    fresh = car.get("fuelStatusFresh", True)
    mass = car.get("fuelKg") if fresh else None
    margin = car.get("fuelMarginLaps") if fresh else None
    observations = tuple(tuple(row) for row in car.get("completedFuel", ()))
    spans = Counter(surfaces[int(start) :])
    if remaining:
        spans[surfaces[int(start)]] -= start - int(start)
    fuel = source = balance = rate = None
    required = variance = 0.0
    used = []
    finish_rate = None
    for surface, span in spans.items():
        profile = profiles.get(surface) or {}
        fp_n = profile.get("fuelLaps", profile.get("playerLaps", 0))
        estimate = rate_for(
            surface, profile.get("kgPerLap"), fp_n, profile.get("fuelSd"), observations
        )
        if estimate is None:
            break
        rate, sd, n, origin, race_n = estimate
        used.append(
            {
                "surface": surface,
                "source": origin,
                "raceLaps": race_n,
                "practiceLaps": fp_n,
                "kgLap": round(rate, 4),
                "sdKg": round(sd, 4),
                "distance": round(span, 3),
            }
        )
        if surface == surfaces[-1]:
            finish_rate = rate
        required += rate * span
        if n >= 2:
            variance += sd**2 * (span + span**2 / n)
    else:
        if used and finish_rate is not None:
            rate = finish_rate
            # A one-lap minimum and a spread allowance. A reserve is not
            # consumption and must never be subtracted from the finish mass.
            reserve = max(rate, 2 * sqrt(variance))
            fuel = {
                "kg": round(required + reserve, 1),
                "reserveLaps": round(reserve / rate, 2),
            }
            source = (
                used[0]["source"]
                if len({r["source"] for r in used}) == 1
                else "Mixed conditions"
            )
            if mass is not None and isfinite(mass):
                balance = mass - required
    if fuel is None:
        used = []
        rate = None
        if remaining and mass and margin is not None and remaining + margin > 0:
            rate = mass / (remaining + margin)
            if valid_rate(rate):
                fuel = {"kg": round(rate * (remaining + 1), 1), "reserveLaps": 1}
                source = "Car fuel estimate"
    return {
        "fuel": fuel,
        "fuelSource": source,
        "fuelSamples": used,
        "fuelRemainingLaps": round(remaining, 3),
        "fuelBalanceKg": round(balance, 3) if balance is not None else None,
        "burnKg": round(required, 3) if used else None,
        "fuelBalanceLaps": round(balance / rate, 3)
        if balance is not None and rate
        else None,
        "saveKgLap": round(max(0, -balance) / remaining, 3)
        if balance is not None and remaining > 0
        else None,
        "overCapacity": bool(
            fuel and car.get("fuelCapacityKg") and fuel["kg"] > car["fuelCapacityKg"]
        ),
    }
