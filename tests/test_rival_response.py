"""Counterfactual pit choices must stay separate from independent pace bounds."""

from unittest.mock import patch

from extension_scores import control
from reaction_scores import grade, metrics
from test_automatic_strategy import active, candidate, race, safety_car_window
from test_rival_engine import obs, simulate

import f125_core
from strategy_calls import apply_strategy
from strategy_comparison import compare, reaction_check


def explore(*, rear=False, gap=1300, **kwargs):
    forecast = f125_core.race_forecast

    def run(*args, **kw):
        field = args[0]
        field[1] = ("ME", gap, *field[1][2:])
        if rear:
            field.append(("BACK", 2600, *field[0][2:]))
            args[6][2].append(("BACK", 4))
            inputs = args[7][0]
            inputs.append(("BACK", *inputs[0][1:]))
            kw["rival_inputs"].append(dict(kw["rival_inputs"][0], code="BACK"))
            kw["mandatory_changes"].append("BACK")
        return forecast(*args, **kw, explore=True, directions=True)

    with patch("f125_core.race_forecast", run):
        return simulate(**kwargs)


def test_next_lap_cover_by_one_or_both_and_extended_run():
    fc = explore(remaining=4, rear=True)
    assert fc["reactionNow"] == [
        ("RIV", -1200, [10, 9, 10, 9, 11, 10]),
        ("BACK", 1400, [10, 10, 9, 9, 11, 10]),
    ]
    assert fc["reactionDrivers"][9][0][2] == [10, 10, 10, 10, 11, 10]
    assert 10 not in fc["reactionDrivers"]
    assert explore(remaining=12)["acceptedReactions"][0] == [1, 1, 1, 1, 2, 1]


def test_same_lap_is_not_a_response_and_missing_evidence_cannot_generate_one():
    for params in (
        {"remaining": 1},
        {"private": True},
        {"lap": 7},
        {"gap": 6101},
        {"stock": []},
    ):
        assert not explore(**params)["reactionNow"]
    assert explore(remaining=2)["reactionNow"][0][2] == [9] * 6


def test_extension_is_a_separate_delayed_stint_even_if_cover_was_unlikely():
    narrow = explore(remaining=12)
    broad = explore(remaining=14)
    # L9 lacks enough support. L12 is a credible early service for a car
    # nominally due on L13. The wider tail still peaks on L14.
    assert narrow["reactionNow"][0][2] == [13, 12, 13, 12, 14, 13]
    assert broad["reactionNow"][0][2] == [13, 12, 13, 12, 14, 13]
    assert broad["rivals"]["RIV"]["projectedStops"] == [(13, "H")]
    assert 13 not in broad["reactionDrivers"]


def test_small_probability_difference_does_not_justify_double_the_shift():
    state = explore(remaining=22, stock=[("H", 200, 14), ("M", 0, 9), ("S", -300, 7)])
    row = state["rivals"]["RIV"]
    assert state["reactionNow"][0][2] == [15, 14, 15, 14, 16, 15]
    probability = dict(row["pitByLap"])
    assert probability[16] < probability[17] < 2 * probability[16]
    assert row["projectedStops"][0][0] == row["nextPitLap"] == 15


def test_distinct_timing_clusters_can_support_a_larger_shift():
    state = explore(remaining=8, stock=[("H", 1100, 9), ("M", 0, 9), ("S", -300, 7)])
    row = state["rivals"]["RIV"]
    assert row["nextPitLap"] == 15
    assert state["reactionNow"][0][2] == [15, 11, 15, 11, 15, 15]
    assert dict(row["pitByLap"])[11] > 4 * dict(row["pitByLap"])[14]


def test_extension_respects_wear_surface_and_a_well_supported_nonstop():
    fast = explore(remaining=12, measured=obs(15))
    assert fast["reactionNow"][0][2][4] == 10
    wet = explore(remaining=12, wet=True)
    assert wet["reactionNow"][0][2] == [9] * 6
    finish = explore(remaining=20, mandatory=False)
    assert finish["reactionNow"][0][2] == [None] * 6


def pair(frame, now, lap):
    fc = frame["forecast"]
    fc.update(
        acceptedReactions=([2] * 6, [0] * 6),
        reactionDrivers={lap: [("RIV", -120, [15, lap + 1, 15, lap + 1, 15, 15])]},
    )
    now["reactions"] = ([1, 2, 1, 2, 1, 1], [0] * 6)
    return fc


def test_erased_gain_falls_through_to_a_robust_second_choice():
    frame = race()
    frame["strategyError"] = {"paceMs": 100, "paceTail": 300}
    hold = [{"lap": 14, "tyre": "H"}]
    first = candidate("A", [(12, "H")], 89000)
    second = candidate("B", [(13, "H")], 90000)
    fc = pair(frame, first, 12)
    second["reactions"] = ([1] * 6, [0] * 6)
    result, _ = compare(frame, [first, second], hold, 91400, [[91000] * 5])
    assert result["change"] and result["attackId"] == "B"
    assert result["responseRejected"][0]["reason"] == "gain_erased"
    first["reactions"][0][1] = 4
    assert reaction_check(fc, hold, first)["reason"] == "loss_exceeds_gain"
    fc["reactionDrivers"].clear()
    assert reaction_check(fc, hold, first) is None


def test_neutral_pit_is_compared_with_waiting_one_lap():
    for flag in ("SC", "VSC"):
        frame, now, wait = safety_car_window(flag)
        fc = pair(frame, now, 10)
        fc["acceptedReactions"] = ([3] * 6, [0] * 6)
        wait["reactions"] = ([2] * 6, [0] * 6)
        apply_strategy(frame, active(((13, "H"),)))
        assert frame["neutralResponseCheck"]["wait"] == wait["stops"]
        assert frame.get("updateReason") != "neutral_pit"


def test_new_neutralisation_does_not_unlock_an_unrelated_later_stop():
    for flag in ("SC", "VSC"):
        # First signal: waiting can also get the discounted stop, so an
        # attractive unrelated plan must not cancel the committed next lap.
        for wait_ms, expected in ((91500, None), (94000, "C")):
            frame, now, wait = safety_car_window(flag)
            wait["remainingMs"] = wait_ms
            frame["strategyError"] = {
                "paceMs": 100, "paceTail": 300, "exitMs": 200, "exitTail": 300
            }
            fc = frame["forecast"]
            fc["basePlan"] = candidate("Base", [(17, "H")], 87000)
            fc["plans"][0].update(remainingMs=90000, scenarioRanks=[1] * 5)
            plan = active(((11, "H"),))
            plan.evidence.update(field={}, surface=None, flag="TRACK CLEAR")
            apply_strategy(frame, plan)
            assert frame["pitLocked"] and frame.get("autoUpdate") == expected
            if expected:
                assert fc["plans"][2]["stops"] == now["stops"]
            else:
                assert frame["holdReason"] == "notice_locked"


def test_missed_stop_repair_cannot_resurrect_a_rejected_neutral_service():
    for flag in ("SC", "VSC"):
        frame, now, wait = safety_car_window(flag)
        fc = pair(frame, now, 10)
        recovery = fc["basePlan"] = candidate("Base", [(13, "H")], 95000)
        recovery.update(scenarioRanks=[2] * 5, reactions=([3] * 6, [0] * 6))
        fc["plans"][0].update(
            remainingMs=90000, scenarioRanks=[1] * 5, reactions=now["reactions"]
        )
        wait["reactions"] = ([2] * 6, [0] * 6)
        apply_strategy(frame, active(((9, "H"),)))
        assert frame["neutralResponseCheck"]["blocked"]
        committed = next(p for p in [*fc["plans"], recovery] if p["id"] == frame["autoUpdate"])
        assert committed["stops"][0]["lap"] > 10


def test_outcomes_require_evidence_and_cover_is_distinct_from_top_choice():
    actor = [3, -400, [10, 9, 10, 9, 10, None], [], "M"]
    car = {
        "stints": [[8, "M"], [255, "H"]],
        "lap": 24,
        "pitStops": 1,
        "result": 3,
        "pit": False,
    }
    row = grade(8, actor, car)
    assert row["action"] == "cover" and row["covered"] and not row["exact"]
    car["stints"][0][0] = 7
    assert grade(8, actor, car)["status"] == "same_lap"
    car.update(stints=[[255, "M"]], pitStops=0, result=2)
    assert grade(8, actor, car)["status"] == "unconfirmed"
    car["result"] = 3
    assert grade(8, actor, car)["action"] == "finish"
    assert grade(8, actor, None)["status"] == "unconfirmed"


def test_simple_extension_control_preserves_distinct_guesses_and_does_not_use_outcomes():
    assert control([10, 9, 10, 9, 13, 10], 8) == {9, 10, 11}
    assert control([10, 9, 10, 9, 10, None], 8) == {9, 10, None}
    assert control([None, 9, None, 9, 14, None], 8) == {9, 10, None}


def test_later_than_us_is_not_necessarily_later_than_predicted():
    actor = [3, -400, [14, 9, 14, 9, 16, 14], [], "M"]
    car = {
        "stints": [[11, "M"], [255, "H"]],
        "lap": 24,
        "pitStops": 1,
        "result": 3,
        "pit": False,
    }
    row = grade(8, actor, car)
    assert row["action"] == "later"
    counted = metrics([{**row, "id": "run", "entryMs": 100, "uid": 4}])
    assert counted["missDirection"] == {"earlier": 1}
