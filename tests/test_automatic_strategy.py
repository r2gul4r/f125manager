from demo_strategy import Plan
from live_timing import measured_wear_life
from race_strategy import lap_review_key
from strategy_calls import apply_strategy, observed, remaining_stops
from voice.strategy_radio import race_call


def test_wear_spike_is_paid_once_and_persistent_wear_changes_the_rate():
    car = {"wheelWear": [52., 40., 40., 40.], "completedWear": [[2., 1., 1., 1.]] * 5}
    assert measured_wear_life(car, 0) == 11
    car["wheelWear"][0] += 5
    car["completedWear"][0] = [5., 1., 1., 1.]
    assert measured_wear_life(car, 0) == 9
    car["completedWear"][:3] = [[5., 1., 1., 1.]] * 3
    assert measured_wear_life(car, 0) == 3
    car["completedWear"] = []
    assert measured_wear_life(car, 0) is None
    car["wheelWear"][0] = 75.
    assert measured_wear_life(car, 0) == 0


def test_defending_depends_on_ranks_and_measured_wear_across_nominal_deficits():
    def compare(life, measured, pit_rank, *, legal=True):
        frame = race(21, direction="A")
        frame.update(fittedLife=life, measuredWearLife=measured, wearObserved=True)
        pit = candidate("Base", [(24, "S")], 93000)
        pit["scenarioRanks"] = [pit_rank] * 5
        frame["forecast"].update(basePlan=pit, plans=[{**pit, "id": "A"}], acceptedMs=91000,
                                 canStretchFittedSet=legal, acceptedAvailable=True,
                                 rankBoundaries=[[90000] * 5, [92000] * 5])
        apply_strategy(frame, active(()))
        return frame

    for life in (9, 7, 4):  # 10 laps left
        assert compare(life, 12, 3)["wearHold"]
        assert compare(life, None, 3)["wearHold"]
        assert compare(life, 6, 3)["updateReason"] == "tyre_life"
        assert compare(life, 12, 1)["updateReason"] == "tyre_life"
        assert compare(life, 12, 3, legal=False)["updateReason"] == "tyre_life"
    assert compare(1, None, 3)["updateReason"] == "tyre_life"
    assert compare(1, 12, 3)["wearHold"]


def test_completed_lap_review_does_not_repeat_on_an_in_lap_wear_spike():
    frame = race(12)
    frame.update(session="42/1", measuredWearLife=10)
    review = lap_review_key(frame)
    frame.update(measuredWearLife=7, fittedLife=7)
    assert lap_review_key(frame) == review
    frame["_lapReviewed"] = True
    apply_strategy(frame, active(()))
    assert "autoUpdate" not in frame
    for key, value in (("lap", 13), ("session", "42/2"), ("flag", "SC"), ("measuredWearLife", 0)):
        assert lap_review_key({**frame, key: value}) != review


def candidate(label, stops, ms):
    return {
        "id": label,
        "stops": [{"lap": n, "tyre": t} for n, t in stops],
        "directionAvailable": True,
        "remainingMs": ms,
        "responseRanksAtMs": [[91000] * 5],
    }


def race(lap=10, history=(), tyre="M", direction=None):
    return {
        "lap": lap,
        "totalLaps": 30,
        "player": 0,
        "automaticStrategy": True,
        "activeDirection": direction,
        "cars": [{"tyre": tyre, "position": 2, "pitStops": len(history)}],
        "observedStints": [{"lap": n, "tyre": t} for n, t in history],
        "fittedLife": 28,
        "flag": "TRACK CLEAR",
        "forecast": {
            "plans": [
                candidate("A", [(10, "H")], 92000),
                candidate("B", [(12, "S"), (21, "H")], 89000),
            ],
            "basePlan": candidate("Base", [(15, "H")], 93000),
            "inventoryKnown": True,
        },
    }


def active(stops):
    return Plan(
        "M",
        stops,
        {"automatic": True, "direction": "A", "measuredStints": 0, "tyre": "M"},
    )


def safety_car_window(flag):
    frame = race(direction="A")
    frame["flag"] = flag
    frame["forecast"]["plans"].append(candidate("C", [(10, "S"), (17, "M")], 100000))
    now = candidate("Neutral", [(10, "H")], 90000)
    now["scenarioRanks"] = [1] * 5
    wait = candidate("Neutral", [(11, "H")], 94000)
    exits = [{"lossMs":10000, "position":4, "trafficAhead":[]}] + [
        {"lossMs":12000, "position":5, "trafficAhead":[("NOR", 350)]} for _ in range(3)]
    frame["forecast"].update(neutralOptions=[now, wait], acceptedMs=95000, acceptedAvailable=True,
                             rankBoundaries=[[91000] * 5], tyreExits=exits)
    return frame, now, wait


def test_neutral_window_can_commit_inside_lock_without_error_history():
    for flag in ("SC", "VSC"):
        frame, now, _ = safety_car_window(flag)
        plan = active(((13, "H"),))
        plan.evidence["flag"] = flag  # Conditions can improve within the same neutralisation.
        apply_strategy(frame, plan)
        assert frame["pitLocked"] and frame["updateReason"] == "neutral_pit"
        assert frame["autoUpdate"] == "C" and frame["forecast"]["plans"][2]["stops"] == now["stops"]


def test_missed_neutral_stop_compares_the_recovery_before_announcing_it():
    frame, now, _ = safety_car_window("SC")
    frame["forecast"]["basePlan"] = candidate("Base", [(13, "H")], 95000)
    frame["forecast"]["basePlan"]["scenarioRanks"] = [2] * 5
    apply_strategy(frame, active(((9, "H"),)))
    assert frame["updateReason"] == "neutral_pit"
    assert frame["forecast"]["plans"][2]["stops"] == now["stops"]


def test_neutral_window_keeps_plan_when_live_comparison_favours_waiting():
    plan = active(((13, "H"),))
    for case in ("green", "life", "crowded", "worse_finish", "continued_sc", "double_stack", "no_gaps"):
        frame, now, wait = safety_car_window("SC")
        if case == "green":
            frame["flag"] = "TRACK CLEAR"
        elif case == "life":
            now["lifeShortfall"] = 1
        elif case == "crowded":
            # Same finish scenarios as both waiting options, worse rejoin and more traffic.
            frame["forecast"]["rankBoundaries"] = [[99000] * 5]
            wait["responseRanksAtMs"] = [[99000] * 5]
            frame["forecast"]["tyreExits"][0].update(position=8, trafficAhead=[("A",100),("B",800)])
        elif case == "worse_finish":
            now["scenarioRanks"][-1] = 3
        elif case == "continued_sc":
            wait["remainingMs"] = 91500  # Waiting wins if it also gets the 2 s neutral discount.
        elif case == "double_stack":
            frame["forecast"]["tactic"] = {"kind":"avoid_double_stack", "strong":True,
                                             "target":"NOR", "tyre":"H", "at":11}
        else:
            frame["forecast"]["tyreExits"] = []
        apply_strategy(frame, plan)
        assert "autoUpdate" not in frame, case


def test_no_prompt_and_three_laps_notice_even_when_immediate_stop_prices_faster():
    frame = race()
    apply_strategy(frame)
    assert frame["autoUpdate"] == "A"
    assert frame["forecast"]["plans"][0]["stops"] == [{"lap": 15, "tyre": "H"}]


def test_normal_pit_advances_schedule_and_does_not_restart_it():
    plan = active(((14, "S"), (24, "H")))
    frame = race(15, [(14, "S")], "S", "A")
    frame["forecast"]["acceptedAvailable"] = True
    apply_strategy(frame, plan)
    assert remaining_stops(frame, plan) == [{"lap": 24, "tyre": "H"}]
    assert frame["stintCheckpoint"] and "autoUpdate" not in frame


def test_off_plan_hard_stint_can_finish_without_inheriting_the_second_stop():
    plan = active(((14, "S"), (24, "H")))
    frame = race(16, [(15, "H")], "H", "A")
    frame["forecast"]["basePlan"] = candidate("Base", [], 90000)
    frame["forecast"]["acceptedAvailable"] = True
    apply_strategy(frame, plan)
    assert frame["updateReason"] == "observed_stop"
    assert frame["forecast"]["plans"][0]["stops"] == []


def test_unexpected_compound_does_not_discard_a_still_viable_later_stop():
    plan = active(((14, "S"), (24, "H")))
    frame = race(16, [(15, "I")], "I", "A")
    frame["forecast"]["acceptedAvailable"] = True
    frame["forecast"]["basePlan"] = candidate("Base", [(22, "M")], 91000)
    apply_strategy(frame, plan)
    assert remaining_stops(frame, plan) == [{"lap": 24, "tyre": "H"}]
    assert frame["stintCheckpoint"] and "autoUpdate" not in frame


def test_locked_stop_holds_until_observed_weather_requires_a_change():
    plan = active(((13, "H"),))
    frame = race(direction="A")
    frame["forecast"]["acceptedAvailable"] = True
    apply_strategy(frame, plan)
    assert frame["pitLocked"] and "autoUpdate" not in frame
    frame["forecast"]["plans"].append(candidate("C", [(10, "I")], 90000))
    frame["forecast"]["tactic"] = {
        "kind": "weather_change",
        "strong": True,
        "tyre": "I",
        "at": 10,
    }
    apply_strategy(frame, plan)
    assert frame["autoUpdate"] == "C" and frame["updateReason"] == "weather"


def test_stale_stint_packet_cannot_replan_on_exit():
    plan = active(((12, "S"), (22, "H")))
    frame = race(13, tyre="S", direction="A")
    apply_strategy(frame, plan)
    assert frame["awaitingStint"] and "autoUpdate" not in frame


def test_last_life_stop_is_rechecked_inside_lock_against_a_legal_finish():
    plan = active(((12, "M"), (29, "S")))
    plan.evidence.update(measuredStints=1, changeReason="tyre_life")
    frame = race(28, [(12, "M")], "M", "A")
    frame["fittedLife"] = 8
    frame["forecast"]["acceptedAvailable"] = True
    frame["forecast"]["basePlan"] = candidate("Base", [], 88000)
    apply_strategy(frame, plan)
    assert frame["autoUpdate"] == "A" and frame["updateReason"] == "tyre_life_recovered"
    assert frame["forecast"]["plans"][0]["stops"] == []

    for blocked in ("rule", "life", "tactical"):
        frame = race(28, [(12, "M")], "M", "A")
        frame["forecast"].update(basePlan=candidate("Base", [], 88000), acceptedAvailable=True)
        frame["forecast"]["compoundChangeRequired"] = blocked == "rule"
        frame["fittedLife"] = 2 if blocked == "life" else 8
        plan.evidence["changeReason"] = "position_gain" if blocked == "tactical" else "tyre_life"
        apply_strategy(frame, plan)
        assert "autoUpdate" not in frame


def test_rewind_mutes_old_box_even_before_forecast_is_ready():
    plan = active(((17, "I"), (22, "W")))
    frame = race(18, tyre="I", direction="C")
    frame.update(session="100/2", mode="race", isRace=True, stintHistoryReady=False,
                 forecast=None, acceptedStops=plan.wire()["stops"])
    apply_strategy(frame, plan)
    assert frame["awaitingStint"]
    assert race_call(frame) is None


def test_off_plan_exit_only_calls_the_repriced_stint_after_commit():
    plan = active(((17, "H"),))
    def exit_frame():
        frame = race(15, [(14, "S")], "S", "A")
        frame.update(session="100/1", mode="race", isRace=True, acceptedStops=[])
        frame["forecast"].update(acceptedAvailable=True, basePlan=candidate("Base", [(25, "M")], 90000))
        frame["fittedLife"] = 12
        return frame

    for missing in ("forecast", "inventory", "life", "rows"):
        frame = exit_frame()
        if missing == "forecast":
            frame["forecast"] = None
        elif missing == "inventory":
            frame["forecast"]["inventoryKnown"] = False
        elif missing == "life":
            frame["fittedLife"] = None
        else:
            frame["forecast"].update(plans=[], basePlan=None)
        apply_strategy(frame, plan)
        assert race_call(frame) is None and "stintCheckpoint" not in frame

    frame = exit_frame()
    apply_strategy(frame, plan)
    assert frame["updateReason"] == "observed_stop" and race_call(frame) is None
    stops = frame["forecast"]["plans"][0]["stops"]
    after = active(((14, "S"), *((s["lap"], s["tyre"]) for s in stops)))
    after.evidence.update(measuredStints=1, tyre="S")
    frame = exit_frame()
    frame.update(plan=after.wire(), acceptedStops=stops)
    apply_strategy(frame, after)
    assert race_call(frame).line == "Box on lap 25 for medium tyres."


def test_change_needs_new_evidence_and_gain_beyond_replay_error():
    frame = race(direction="A")
    basis = {**observed(frame), "automatic": True, "direction": "A"}
    plan = Plan("M", ((17, "H"),), basis)
    frame["cars"][0]["position"] = 3
    frame["forecast"].update(
        acceptedAvailable=True, acceptedMs=95000, rankBoundaries=[[91000] * 5]
    )
    frame["forecast"]["plans"][1] = candidate("B", [(15, "S"), (23, "H")], 89000)
    frame["strategyError"] = {
        "paceMs": 7000,
        "exitMs": 100,
        "paceTail": 7000,
        "exitTail": 100,
    }
    apply_strategy(frame, plan)
    assert "autoUpdate" not in frame
    frame["strategyError"].update(paceMs=900, paceTail=900)
    frame["cars"][0]["position"] = 2
    apply_strategy(frame, plan)
    assert "autoUpdate" not in frame
    frame["cars"][0]["position"] = 3
    apply_strategy(frame, plan)
    assert frame["autoUpdate"] == "B" and frame["updateReason"] == "position_gain"
