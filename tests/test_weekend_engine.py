from demo_strategy import Plan
from practice_sim import meeting
from race_strategy import RacePlanStore
from weekend_chain import opening


def grid():
    return {
        "uid": "101",
        "format": 2026,
        "epoch": 1,
        "seasonLink": 9,
        "weekendLink": 7,
        "track": 11,
        "strategyRules": (13, 79),
        "sessionType": 15,
        "raceKind": "race",
        "totalLaps": 20,
        "player": 0,
        "weather": 0,
        "cars": [
            {
                "slot": 0,
                "compound": 17,
                "lap": 1,
                "pitStops": 0,
                "tyreSets": [(17, 5, True, 11, 0, True), (18, 0, True, 16, 0, False)],
            }
        ],
    }


def test_chain_uses_verified_draft_and_survives_restart(tmp_path):
    raw = grid()
    chain = RacePlanStore(tmp_path).chain
    chain.remember(
        meeting(raw),
        "race",
        {
            "total": 20,
            "segments": [{"tyre": "M", "start": 0}, {"tyre": "H", "start": 9}],
        },
    )
    saved = RacePlanStore(tmp_path).chain.read(raw)
    assert opening(raw, {}, 20000, saved)["stops"] == [{"lap": 9, "tyre": "H"}]
    assert opening(raw, {}, 20000, saved)["source"] == "weekend"
    for k, v in (
        ("seasonLink", 8),
        ("weekendLink", 8),
        ("totalLaps", 16),
        ("track", 2),
        ("raceKind", "sprint"),
    ):
        assert chain.read({**raw, k: v}) is None
    raw["cars"][0]["tyreSets"][0] = (17, 40, True, 6, 0, True)
    adjusted = opening(raw, {}, 20000, saved)
    assert adjusted["source"] == "allocation" and adjusted["stops"][0]["lap"] <= 6
    raw["cars"][0]["pitStops"] = 1
    assert opening(raw, {}, 20000, saved) is None


def test_rewind_before_decision_does_not_restore_future(tmp_path):
    store = RacePlanStore(tmp_path)
    store.commit("live/gp", "122/3", Plan("S", ((8, "H"),)), decision=(4, 500, "A"))
    assert store.selection("live/gp", "122/3", 4, 501)[1] == "A"
    assert store.selection("live/gp", "122/3", 3, 5000) == (None, None)
    assert RacePlanStore(tmp_path).selection("live/gp", "122/3", 4, 501) == (None, None)


def test_pit_return_never_enters_baseline_even_if_legacy_marked_used():
    from practice_sim import summarize

    good = {
        "ms": 90000,
        "deltaWear": [3] * 4,
        "fuelKg": 1.5,
        "completed": True,
        "used": True,
    }
    traffic = {**good, "reasons": ["traffic"], "used": False}
    extra = {
        **good,
        "ms": 45000,
        "deltaWear": [20] * 4,
        "fuelKg": 0.4,
        "completed": False,
    }
    for reason in ("partial lap", "pit lane", "in lap"):
        for n in (1, 3, 4, 10):
            report = summarize(
                [good] * (n - 1) + [traffic, {**extra, "reasons": [reason]}]
            )
            assert report["lapsUsed"] == report["total"] == n
            assert (report["kgPerLap"], report["wearPct"], report["paceMs"]) == (
                1.5,
                3,
                90000,
            )
    assert summarize([good, good, traffic])["lapsUsed"] == 3


def test_grid_keeps_feasible_draft_and_rejects_new_rule():
    from race_life import planned_grid

    raw = grid()
    prior = {
        "total": 20,
        "start": "M",
        "surface": 0,
        "stops": [{"lap": 9, "tyre": "H"}],
    }
    chart = planned_grid(raw, {}, 20000, prior=prior)
    assert chart["retained"] and chart["segments"][0]["end"] == 9
    raw["requiredTyres"] = [["S"]]
    assert not planned_grid(raw, {}, 20000, prior=prior)["segments"]


def test_grid_menu_rules_before_inventory_are_bound_to_race_uid(tmp_path):
    from grid_menu import MenuEvidence

    chain = RacePlanStore(tmp_path).chain
    raw = grid()
    menu = MenuEvidence(20, 0, "race", (), (("H",),))
    chain.observe_menu(raw["uid"], menu._replace(ambiguous=True))
    assert not chain.requirements(raw)
    chain.observe_menu(raw["uid"], menu)
    assert chain.requirements(raw) == menu.required
    for k, v in (("uid", "102"), ("totalLaps", 9), ("raceKind", "sprint")):
        assert not chain.requirements({**raw, k: v})


def test_pace_excludes_unfinished_first_sector_and_slow_laps():
    from live_timing import running_pace

    car = {"lap": 2, "lastMs": 91000, "currentMs": 4700, "distance": 500, "pit": 0}
    assert running_pace(car, 5000, (), [1700, 3400]) == (91000, False)
    assert running_pace({**car, "slowLaps": [1]}, 5000) == (0, False)
    flying = {**car, "launchDeltaMs": -3100}
    assert running_pace(flying, 5000) == (87900, True)
    assert running_pace({**flying, "lap": 3}, 5000) == (91000, False)
    assert running_pace({**flying, "pit": 1}, 5000) == (91000, False)
    assert running_pace(flying, 5000, [1]) == (0, False)


def test_measured_reserve_and_legal_finish():
    from live_timing import legal_finish
    from race_life import fuel_estimate

    data = {"kgPerLap": 1.5, "playerLaps": 3, "fuelSd": 0.01}
    assert fuel_estimate({0: data}, [0] * 20, 0, {})["fuel"]["kg"] == 31.5
    assert (
        fuel_estimate({0: {**data, "fuelSd": 0.2}}, [0] * 20, 0, {})["fuel"]["kg"]
        > 31.5
    )
    raw = grid()
    car = raw["cars"][0]
    raw["requiredTyres"] = [["H"]]
    assert not legal_finish(raw, car, [{"tyre": "S"}])
    assert legal_finish(raw, car, [{"tyre": "H"}])
    raw.update(track=5, strategyRules=(0, 79))
    assert not legal_finish(raw, car, [{"tyre": "H"}])
    assert legal_finish(raw, car, [{"tyre": "S"}, {"tyre": "H"}])


def test_equal_unpriced_restart_choices_prefer_more_life():
    from race_life import restart_chart

    raw = grid()
    car = raw["cars"][0]
    car.update(
        lap=11,
        compound=16,
        stints=[(255, 16)],
        tyreSets=[
            (16, 35, True, 3, 0, True),
            (17, 1, True, 12, 0, False),
            (18, 2, True, 18, 0, False),
        ],
    )
    for _ in range(2):
        chart = restart_chart(raw, {}, {}, 20000)
        assert [(s["tyre"], s["end"]) for s in chart["segments"]] == [("H", 20)]
        car["tyreSets"].reverse()


def test_review_only_compares_observed_outcomes():
    import json

    from strategy_review import review

    raw = grid()
    raw["cars"][0].update(
        result=3, lap=20, position=4, currentMs=90000, pitStops=1, stints=[(8, 17), (255, 18)]
    )
    raw["cars"].append({"slot": 1, "stints": [(10, 17), (255, 18)]})
    basis = {
        "metrics": {"central": 3},
        "priorServices": 0,
        "rivalWindows": [
            {"slot": 1, "window": [10, 12], "completed": 0},
            {"slot": 2, "window": [1, 3], "completed": 0},
        ],
    }

    def evaluate(lap):
        plan = {
            "start": "M",
            "stops": [{"lap": lap, "tyre": "H"}],
            "strategyEvidence": basis,
        }
        return review(raw, [(1, 0, "A", json.dumps(plan))])["changes"][0]

    assert evaluate(9)["finishError"] == 1
    assert evaluate(8)["finishError"] is None
    raw["cars"][0]["pitStops"] = 0
    # A red-flag or incomplete service record is not a confirmed pit match.
    assert evaluate(9)["finishError"] is None
    raw["cars"][0]["pitStops"] = 1
    windows = evaluate(9)["rivalWindows"]
    assert len(windows) == 1 and windows[0]["hit"] and windows[0]["actual"] == 11
