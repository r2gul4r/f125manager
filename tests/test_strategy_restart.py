"""Restart observations are independent of ordinary pit lane work."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_strategy_journal import raw

import strategy_restart as red
from demo_strategy import Plan
from live_timing import legal_finish


def stage():
    state = raw()
    state.update(
        sessionType=15,
        timingFrame=500,
        weather=0,
        totalLaps=14,
        strategyRules=[0, 4, 0, 1, 35, 1],
        events=[(600, "RDFL", 255, 2)],
    )
    me = state["cars"][0]
    me.update(
        lap=2,
        compound=16,
        age=1,
        pitStops=0,
        stints=[(255, 16)],
        result=2,
        pit=False,
        tyreSets=[(16, 11, False, 4, 0, True), (17, 5, True, 13, 0, False)],
    )
    log = red.RestartLedger()
    assert not log.update(state, me, None)
    state.update(timingFrame=700, events=[(800, "LGOT", 255, 4), *state["events"]])
    me.update(
        lap=4,
        pitStops=1,
        stints=[(255, 17)],
        compound=17,
        tyreSets=[(16, 11, False, 4, 0, False), (17, 5, True, 13, 0, True)],
    )
    return state, me, log


def test_red_change_keeps_observed_original_and_does_not_rewrite_or_double_count():
    state, me, log = stage()
    original = deepcopy(state)
    entries = log.update(state, me, None)
    assert len(entries) == 1
    assert log.update(state, me, None) == entries
    cooked = red.strategy_view(state, entries)
    assert state == original
    assert cooked["cars"][0]["stints"] == [(3, 16), (255, 17)]
    assert cooked["cars"][1] is state["cars"][1]
    assert legal_finish(cooked, cooked["cars"][0], [])
    assert red.with_history(cooked["cars"][0], entries) is cooked["cars"][0]
    # Restore the effective history after resuming a saved decision.
    state["events"] = []
    saved = SimpleNamespace(evidence={"restartServices": entries})
    assert red.RestartLedger().update(state, me, saved) == entries
    log.rewind(701)
    assert log.update(state, me, None) == entries
    log.rewind(699)
    assert not log.update(state, me, None)
    state.update(uid=98)
    assert not log.update(state, me, None)


@pytest.mark.parametrize(
    "case",
    [
        "missing_go",
        "same_set",
        "stale",
        "same_tyre",
        "history_present",
        "slot_unknown",
        "rewound",
        "late",
        "in_pit",
    ],
)
def test_no_inferred_restart_without_all_signals(case):
    state, me, log = stage()
    if case == "missing_go":
        state["events"].pop(0)
    if case == "same_set":
        me["tyreSets"].reverse()
    if case == "stale":
        me["stints"] = [(255, 16)]
    if case == "same_tyre":
        me["compound"] = 16
        me["stints"] = [(255, 16)]
        me["tyreSets"][1] = (16, 0, True, 7, 0, True)
    if case == "history_present":
        me["stints"] = [(3, 16), (255, 17)]
    if case == "slot_unknown":
        me.pop("tyreSets")
    if case == "rewound":
        log.rewind(401)
    if case == "late":
        me["lap"] = 5
    if case == "in_pit":
        me["pit"] = True
    assert log.update(state, me, None) == []


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "rain",
        "wrong_compound",
        "short_life",
        "required_hard",
        "two_left",
        "paused",
        "unpriced_set",
        "penalty",
    ],
)
def test_last_planned_set_after_restart_can_be_recorded_before_gaps_only_if_executable(
    case,
):
    state, me, log = stage()
    changes = log.update(state, me, None)
    state = red.strategy_view(state, changes)
    plan = Plan("S", ((7, "M"),), {"automatic": True, "measuredStints": 0})
    frame = {
        "restartServices": changes,
        "stintHistoryReady": True,
        "automaticStrategy": True,
        "pendingPitReview": True,
        "canPlan": True,
        "flag": "TRACK CLEAR",
        "forecastWait": "Waiting for timing gaps",
        "lap": 4,
        "fittedLife": 11,
    }
    if case == "rain":
        state["weatherOutlook"] = [(5, 3, 85)]
    if case == "wrong_compound":
        plan = Plan("S", ((8, "H"),), plan.evidence)
    if case == "short_life":
        frame["fittedLife"] = 10
    if case == "required_hard":
        state["requiredTyres"] = [["H"]]
    if case == "two_left":
        plan = Plan("S", ((6, "H"), (11, "M")), plan.evidence)
    if case == "paused":
        frame["paused"] = True
    if case == "unpriced_set":
        frame["forecastWait"] = "Waiting for tyre history"
    if case == "penalty":
        frame["raceAdvice"] = {"serve_penalty": "Drive through"}
    assert red.completed_last_set(state, frame, plan) is (case == "ok")
