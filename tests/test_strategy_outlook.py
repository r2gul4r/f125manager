"""A corroborated dry-to-wet interval may affect planning, not the current surface."""

import pytest

from live_timing import strategy_weather_laps, weather_laps


def race(**kwargs):
    return {
        "weather": 2,
        "totalLaps": 22,
        "forecastApproximate": False,
        "weatherOutlook": [(0, 2, 20), (5, 2, 24), (10, 3, 42), (15, 3, 73)],
        **kwargs,
    }


def test_persistent_front_is_bracketed_on_the_same_lap_clock():
    sample = race()
    # Midpoint 7.5 minutes. First new lap at or beyond that time.
    assert strategy_weather_laps(sample, 11, 0, 90000) == {15: 0, 16: 1, 21: 1}
    assert strategy_weather_laps(sample, 11, 1, 90000) == {15: 0, 17: 1, 22: 1}
    assert weather_laps(sample["weatherOutlook"], 11, 0, 90000, 22) == {15: 0, 21: 1}
    assert sample["weather"] == 2
    assert strategy_weather_laps(race(totalLaps=16), 11, 0, 90000) == {15: 0}
    assert strategy_weather_laps(sample, 11, 0, 0) == {}


@pytest.mark.parametrize(
    "patch",
    [
        {"forecastApproximate": True},
        {"forecastApproximate": None},
        {"weather": 1},
        {"safety": 1},
        {"yellow": True},
        {"weatherOutlook": [(0, 2, 20), (5, 3, 87), (10, 2, 10)]},
        {"weatherOutlook": [(0, 2, 20), (5, 3, 30), (10, 3, 52)]},
        {"weatherOutlook": [(0, 2, 20), (5, 3, 80), (10, 3, 38)]},
        {"weatherOutlook": [(0, 2, 20), (10, 3, 70), (15, 3, 72)]},
        {"weatherOutlook": [(0, 2, 20), (5, 2, 30), (5, 3, 85), (10, 3, 85)]},
        {"weatherOutlook": [(0, 2, 20), (5, 3, 80)]},
        {"weatherOutlook": [(0, 3, 54), (5, 3, 85), (10, 3, 85)]},
    ],
)
def test_uncertain_isolated_or_mismatched_forecasts_keep_nominal_clock(patch):
    sample = race(**patch)
    assert strategy_weather_laps(sample, 7, 0, 90000) == weather_laps(
        sample["weatherOutlook"], 7, 0, 90000, 22
    )


def test_interpolation_never_moves_a_change_to_this_lap_or_the_last_lap():
    sample = race(weatherOutlook=[[0, 2, 25], [5, 3, 62], [10, 3, 67]])
    assert strategy_weather_laps(sample, 10, 0, 160000) == {12: 1, 14: 1}
    assert (
        strategy_weather_laps(race(**{**sample, "totalLaps": 12}), 10, 0, 90000) == {}
    )
