"""Guard the comparison protocol independently from strategy model results."""

from collections import Counter

import pytest
from strategy_integrity import announced_stops, check_delivery
from strategy_replay import compare, matched_laps, score_rivals, ticks, valid_cost


def test_a_passed_lap_cannot_be_counted_as_a_pit_or_renew_a_call():
    request = {
        "revision": 4,
        "at": 16,
        "tyre": "H",
        "lap": 8,
        "epoch": 1,
        "observedVisits": 0,
    }
    row = {
        "id": "test",
        "uid": "3",
        "commits": [
            {
                "revision": 4,
                "t": 400,
                "epoch": 1,
                "visits": 0,
                "stops": [{"lap": 7, "tyre": "S"}, {"lap": 16, "tyre": "H"}],
            }
        ],
        "alerts": [[800, ["3/1", 8, "Box this lap for soft tyres."]]],
        "radioLinks": [[800, "3/1", 8, 4]],
        "mfdRequests": [request],
    }
    issues = []
    check_delivery(row, issues, Counter())
    assert [item[2] for item in issues] == [
        "wrong MFD service",
        "expired box instruction",
    ]
    request["observedVisits"] = 1
    row["alerts"][0][-1][-1] = "Stay out."
    issues = []
    check_delivery(row, issues, Counter())
    assert not issues
    row["alerts"][0][-1][-1] = "Box next lap for hard tyres."
    check_delivery(row, issues, Counter())
    assert issues[0][2] == "wrong radio service"


def test_parse_every_spoken_stop_including_split_sentences():
    text = (
        "Our plan has changed. Box this lap for soft tyres. "
        "Box on lap 18 for intermediate tyres."
    )
    assert list(announced_stops(12, text)) == [
        {"lap": 12, "tyre": "S"},
        {"lap": 18, "tyre": "I"},
    ]
    assert list(announced_stops(12, "Stay out. Box in 3 laps. Wet tyres.")) == [
        {"lap": 15, "tyre": "W"}
    ]


@pytest.mark.parametrize(
    "last,expected", [(0, [0]), (800, [0, 400, 800]), (900, [0, 400, 800, 900])]
)
def test_sampling_does_not_duplicate_or_skip_eof(last, expected):
    assert list(ticks(last)) == expected


def test_reject_invalid_replay_schedule_or_inconsistent_cost():
    valid = {
        "stops": [{"lap": 4}, {"lap": 9}],
        "remainingMs": 70000,
        "timeCostsMs": {"pit": 20000, "pace": 50000},
    }
    assert valid_cost(valid, 4, 10)
    assert not valid_cost(valid, 5, 10)
    assert not valid_cost(valid, 4, 9)
    assert not valid_cost({**valid, "remainingMs": 70001}, 4, 10)
    assert not valid_cost({**valid, "stops": [{"lap": 6}] * 2}, 4, 10)


def test_manifest_and_sampling_mismatch_cannot_pass():
    example = {
        "manifest": "first",
        "ticks": 10,
        "id": "file",
        "track": 1,
        "commits": [],
        "alerts": [],
    }
    assert not compare(example, example)["decisions"]
    for change in ({"manifest": "second"}, {"ticks": 9}):
        with pytest.raises(ValueError):
            compare(example, {**example, **change})


def test_only_completed_rival_outcomes_on_surviving_branch():
    pred = {"prior": [], "tyre": 17}
    raw = {
        "cars": [
            {
                "slot": 2,
                "stints": [(255, 17)],
                "result": 2,
                "pitStops": 0,
                "lap": 14,
                "pit": False,
            }
        ]
    }
    forecasts = {(1, 2, 10): pred, (2, 2, 10): pred}
    assert not score_rivals(forecasts, {(2, 2): 9}, raw)
    raw["cars"][0]["result"] = 3
    [no_stop] = score_rivals(forecasts, {(2, 2): 9}, raw)
    assert no_stop["actual"] is None and no_stop["epoch"] == 2
    raw["cars"][0].update(stints=[(11, 17), (255, 18)], pitStops=1)
    [pit] = score_rivals(forecasts, {(2, 2): 9}, raw)
    assert pit["actual"] == 12 and pit["total"] == 1


def test_counterfactual_is_never_matched_to_actual_position():
    raw = {
        "player": 0,
        "epoch": 3,
        "cars": [
            {"slot": 0, "stints": [(11, 17), (255, 18)], "result": 3, "pitStops": 1}
        ],
        "finalClassification": {"slot": 0, "status": 3, "position": 2},
    }
    row = {
        "epoch": 3,
        "held": True,
        "auto": True,
        "available": True,
        "rank": 3,
        "lap": 11,
        "t": 98000,
        "fitted": 17,
        "strategy": [{"lap": 12, "tyre": "H"}],
    }
    assert matched_laps([row], raw)[0]["actual"] == 2
    for change in (
        {"strategy": []},
        {"strategy": [{"lap": 12, "tyre": "S"}]},
        {"epoch": 2},
        {"fitted": 18},
        {"held": False},
    ):
        assert not matched_laps([{**row, **change}], raw)
