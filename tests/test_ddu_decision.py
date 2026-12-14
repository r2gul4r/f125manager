"""Read-only DDU prices must refer to the real incumbent, lap and set."""

from copy import deepcopy

import pytest

from race_strategy import PUBLISHED_FIELDS, decision_display


def decision():
    old = [{"lap": 13, "tyre": "H"}, {"lap": 22, "tyre": "S"}]
    new = [{"lap": 15, "tyre": "H"}, {"lap": 22, "tyre": "S"}]
    frame = {
        "lap": 4,
        "flag": "TRACK CLEAR",
        "weather": {"surface": 0},
        "player": 0,
        "cars": [{"tyre": "M", "pitStops": 0}],
        "acceptedStops": new,
        "forecast": {"acceptedAvailable": True},
    }
    basis = {
        "lap": 4,
        "flag": "TRACK CLEAR",
        "surface": 0,
        "visits": 0,
        "tyre": "M",
        "action": "revise",
        "changeReason": "position_gain",
        "priorStops": old,
        "metrics": {"expectation": {"rank": 8.95}},
        "comparison": {
            "change": True,
            "holdStops": deepcopy(old),
            "attackStops": deepcopy(new),
            "expected": {
                "holdRank": 9.29,
                "attackRank": 8.95,
                "gain": 0.34,
                "gainAfterError": 0.22,
                "gainProbability": 0.32,
                "sameProbability": 0.58,
                "lossProbability": 0.10,
                "hold": {"timeMs": 123},
            },
        },
    }
    return frame, basis


def test_committed_display_is_compact_and_does_not_reopen_an_offer():
    frame, basis = decision()
    original = deepcopy((frame, basis))
    display = decision_display(frame, basis, None)
    assert "decisionDisplay" in PUBLISHED_FIELDS
    assert display["average"] == 8.95
    assert display["previous"] == basis["priorStops"]
    assert display["expected"]["gainAfterError"] == 0.22
    assert "hold" not in display["expected"]
    assert "decisionComparison" not in frame
    assert original == (frame, basis)


@pytest.mark.parametrize("side", ["holdStops", "attackStops"])
def test_recovery_price_never_credited_to_the_previous_schedule(side):
    frame, basis = decision()
    basis["comparison"][side][1]["tyre"] = "M"
    display = decision_display(frame, basis, None)
    assert display["average"] == 8.95
    assert "expected" not in display
    assert display["previous"][0]["lap"] == 13


@pytest.mark.parametrize(
    "edit",
    [
        {"holdReason": "position_risk"},
        {"decisionComparison": {"change": False}},
        {"flag": "VSC"},
        {"lap": 5},
        {"weather": {"surface": 1}},
        {"cars": [{"tyre": "H", "pitStops": 0}]},
        {"cars": [{"tyre": "M", "pitStops": 1}]},
    ],
)
def test_reassessment_clears_previous_gain_and_uses_current_average(edit):
    frame, basis = decision()
    frame.update(edit)
    assert decision_display(frame, basis, 6.7) == {"lap": frame["lap"], "average": 6.7}
    assert decision_display(frame, basis, None)["average"] is None


@pytest.mark.parametrize(
    "edit",
    [
        {"pendingPitReview": True},
        {"awaitingStint": True},
        {"planUnavailable": True},
        {"flag": "RED"},
        {"rainWatch": {"lap": 7}},
        {"forecast": {"acceptedAvailable": False}},
        {"cars": [{"pit": True}]},
        {"lap": 16},
        {"acceptedStops": None},
        {"raceFinished": True},
    ],
)
def test_unconfirmed_or_expired_forecast_has_no_price(edit):
    frame, basis = decision()
    frame.update(edit)
    assert decision_display(frame, basis, 4.7) is None


def test_stay_out_is_a_valid_price_and_an_initial_plan_has_no_gain():
    frame, basis = decision()
    frame["acceptedStops"] = []
    basis["comparison"]["attackStops"] = []
    assert decision_display(frame, basis, None)["expected"]["gain"] == 0.34
    basis["action"] = "initial"
    assert decision_display(frame, basis, None) == {"lap": 4, "average": 8.95}
