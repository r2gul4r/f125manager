"""Stopping voluntarily after a neutralised service is a separate hypothesis."""

import f125_core
from live_timing import neutral_stint_starts


def sim(
    remaining=20, life=21, at=12, age=4, lap=17, service=True, weather=False, done=1
):
    sets = [("H", -75, life), ("M", 250, 10), ("S", -970, 12), ("I", 3300, 31)]
    field = [("RIV", 0, "H", age, 66000, []), ("ME", 2200, "M", 12, 66000, [])]
    return f125_core.race_forecast(
        field,
        1,
        (lap, 36),
        (0, False, False),
        20300,
        [],
        ([(20, 1)] if weather else [], sets, [("RIV", remaining)], None),
        ([(code, sets, 0, False, False, None, []) for code, *_ in field], None),
        rival_inputs=[
            {
                "code": "RIV",
                "lap": lap,
                "age": age,
                "done": done,
                "minimum": 0,
                "previous": None,
                "peers": [],
                "wear": 5.0,
                "patterns": [],
            }
        ],
        neutral_starts=[("RIV", at, life)] if service else None,
    )["rivals"]["RIV"]


def test_stint_budget_uses_only_confirmed_public_changes_and_fresh_spares():
    car = {
        "code": "RIV",
        "lap": 17,
        "compound": 18,
        "pitStops": 1,
        "tyreDataPublic": True,
        "neutralStops": bytes([12]),
        "stints": [(11, 17), (255, 18)],
        "tyreSets": [(18, 0, True, 21, 0, False), (18, 0, True, 21, 0, False)],
    }
    eligible = [{"code": "RIV", "done": 1, "previous": None}]
    assert neutral_stint_starts([car], eligible) == [("RIV", 12, 21)]
    assert neutral_stint_starts([car], []) == []
    assert (
        neutral_stint_starts([car], [{"code": "RIV", "done": 1, "previous": 12}]) == []
    )
    for patch in (
        {"tyreDataPublic": False},
        {"tyreDataPublic": None},
        {"exceptionalStops": [12]},
        {"stints": [(255, 17), (11, 17), (255, 18)]},
        {"stints": [(11, 17), (11, 16), (255, 18)], "pitStops": 2},
        {"stints": [(13, 17), (11, 16), (255, 18)], "pitStops": 2},
        {"pit": True},
        {"pitStops": 2},
        {"lap": 12},
        {"neutralStops": [8]},
        {"stints": [(11, 17)]},
        {"stints": [(11, 17), (255, 16)]},
        {
            "tyreSets": [
                (18, 4, True, 21, 0, False),
                (18, 0, False, 21, 0, False),
                (18, 0, True, 21, 0, True),
                (17, 0, True, 20, 0, False),
            ]
        },
    ):
        assert neutral_stint_starts([dict(car, **patch)], eligible) == []


def test_planned_second_service_and_flag_are_both_retained():
    flag = sim(service=False)
    marginal = sim()
    saved = sim(remaining=23)
    assert flag["expectedStops"] == 1 and flag["nextPitLap"] is None
    assert marginal["expectedStops"] == 2 and marginal["nextPitLap"] >= 17
    assert marginal["nextPitLap"] == marginal["projectedStops"][0][0]
    assert len(marginal["projectedStops"]) == 1
    assert 0 < marginal["noMoreStops"] < 50 < saved["noMoreStops"] < flag["noMoreStops"]
    assert abs(sum(p for _, p in marginal["stopProbabilities"]) - 100) <= 1
    assert (
        abs(sum(p for _, p in marginal["pitByLap"]) + marginal["noMoreStops"] - 100)
        <= 3
    )
    # Never invent a stop on stale, mismatched, already exhausted or wet schedules.
    for patch in (
        {"at": 7},
        {"done": 0},
        {"life": 25},
        {"weather": True},
        {"remaining": 12},
        {"lap": 35, "age": 22, "remaining": 4},
    ):
        assert (
            sim(**patch) == sim(**patch, service=False)
            or sim(**patch)["noMoreStops"] == 100
        )
