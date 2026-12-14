"""Only same-car/same-clock evidence can support a model comparison."""

import pytest
from strategy_scores import control, paired


def run(**change):
    case = {
        "epoch": 0,
        "slot": 8,
        "t": 1000,
        "prior": [],
        "at": 4,
        "count": 1,
        "tyre": 17,
        "prob": [20, 70, 100],
        "near": True,
        "mismatch": False,
        "safety": 0,
        "weather": 1,
        "lap": 4,
        "actual": 6,
        "total": None,
        "totalLaps": 24,
        "stockLife": 3,
        "noMore": 0,
    }
    return {
        "r": {"track": 5, "uid": "123", "matched": [], "rivals": [{**case, **change}]}
    }


def test_timing_brier_on_current_and_following_laps():
    report, bins = paired(run(), run(at=5))
    group = report["groups"]["near"]
    assert group["trial"]["withinOnePct"] == 100
    assert group["base"]["withinOnePct"] == 0
    assert group["trial"]["countPct"] is None
    assert group["trial"]["brier"] == [0.04, 0.09, 0.0]
    assert group["lifeOnly"]["withinOnePct"] == 100
    assert group == report["groups"]["circuit%4=1"]
    assert ["near", "trial", 3, 70, 89, 1, 70, 100] in bins


def test_no_pit_is_not_a_hit_for_timing_and_missing_predictions_are_counted():
    data = run(actual=None, total=1, at=None, noMore=100)
    report, _ = paired(data, data)
    row = report["groups"]["all"]["trial"]
    assert row["actualNext"] == 0 and row["withinOnePct"] is None
    assert row["noFurtherHitPct"] == 100 and row["noFurtherBrier"] == 0
    assert control({"lap": 10, "stockLife": 2, "totalLaps": 11}) is None
    report, _ = paired(run(), run(t=1100))
    assert report["baseOnly"] == report["trialOnly"] == 1
    with pytest.raises(ValueError):
        paired(run(), run(actual=16))
