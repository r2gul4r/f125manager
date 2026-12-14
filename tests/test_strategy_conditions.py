import pytest
from test_automatic_strategy import active, candidate, race

from race_strategy import lap_review_key
from strategy_calls import apply_strategy, observed


def setup_case(kind="cover"):
    frame = race()
    frame["cars"].append(
        {"code": "RIV", "position": 1, "tyre": "M", "pit": False, "pitStops": 0}
    )
    frame.update(session="1/2", strategyError={"paceMs": 150, "paceTail": 300})
    fc = frame["forecast"]
    plan = active(((12, "H"),))
    plan.evidence.update(observed(frame))
    now = kind == "cover"
    at = 10 if now else 11
    fc.update(
        tactic={
            "kind": kind,
            "strong": True,
            "target": "RIV",
            "tyre": "H",
            "at": at,
            "speech": "test",
            "comparisons": [[10, 750 if now else -400, -400 if now else 750]],
        },
        acceptedAvailable=True,
        acceptedMs=99000,
        rankBoundaries=[[91000] * 5],
        searchOptions=[
            {**candidate("option-3", [(at, "H")], 86000), "scenarioRanks": [1] * 5}
        ],
    )
    # Replace an unpriced duplicate of the first scheduled stop.
    fc["plans"] = [
        candidate("A", [(12, "H")], 99000),
        candidate("B", [(14, "H")], 104000),
        candidate("C", [(15, "H")], 110000),
    ]
    return frame, plan


@pytest.mark.parametrize("kind", ["cover", "overcut"])
def test_real_pit_and_post_cycle_margin_can_reopen_a_locked_window(kind):
    f, plan = setup_case(kind)
    f["cars"][1].update(pit=kind == "cover", pitStops=int(kind == "overcut"))
    apply_strategy(f, plan)
    assert f["autoUpdate"] == "C" and f["updateReason"] == kind
    assert f["conditionalPit"]["state"] == "call"
    assert f["conditionalPit"]["observed"]
    assert f["forecast"]["plans"][2]["stops"] == [
        {"lap": 10 if kind == "cover" else 11, "tyre": "H"}
    ]
    assert f["decisionComparison"]["clearedScenarios"] == 5


@pytest.mark.parametrize(
    "case",
    [
        "future",
        "unseen",
        "late",
        "weak",
        "small",
        "no_error",
        "illegal",
        "rank",
        "extra",
        "cooldown",
        "unknown",
    ],
)
def test_condition_alone_does_not_overrule_the_incumbent(case):
    f, plan = setup_case()
    f["cars"][1]["pit"] = case != "unseen"
    fc = f["forecast"]
    if case == "future":
        fc["tactic"]["comparisons"][0][0] = 11
    elif case == "late":
        f["pitApproach"] = {"late": True}
    elif case == "weak":
        fc["tactic"]["strong"] = False
    elif case == "small":
        fc["tactic"]["comparisons"] = [[10, 100, -30]]
    elif case == "no_error":
        f.pop("strategyError")
    elif case == "illegal":
        fc["searchOptions"][0]["compoundRuleMet"] = False
    elif case == "rank":
        fc["searchOptions"][0]["responseRanksAtMs"] = [[80000] * 5]
    elif case == "extra":
        fc["searchOptions"][0]["stops"].append({"lap": 18, "tyre": "S"})
    elif case == "cooldown":
        f["flag"] = "YELLOW"
    elif case == "unknown":
        f["cars"][1]["code"] = "UNK"
    apply_strategy(f, plan)
    assert "autoUpdate" not in f
    assert (f.get("conditionalPit") or {}).get("state") != "call"


def test_pit_entry_reopens_same_lap_outside_local_order_once():
    f, _ = setup_case()
    other = f["cars"][1]
    call = f["forecast"]["tactic"]
    before = lap_review_key(f)
    other.update(pit=True, position=11)
    after = lap_review_key(f)
    assert after != before
    call["comparisons"][0][1] += 20
    other["position"] = 15
    assert lap_review_key(f) == after
    call["comparisons"][0][0] += 1
    assert lap_review_key(f) == before
    call["comparisons"][0][0] -= 1
    f["cars"].append(dict(other))
    assert lap_review_key(f) == before


def test_shadow_does_not_trigger_a_change_when_inputs_are_unchanged():
    frame = race()
    plan = active(((17, "H"),))
    plan.evidence.update(observed(frame))
    frame["forecast"].update(
        acceptedAvailable=True,
        acceptedMs=97000,
        rankBoundaries=[[91000] * 5],
        searchOptions=[candidate("option-1", [(14, "H")], 86000)],
    )
    frame["strategyError"] = {"paceMs": 150, "paceTail": 300}
    apply_strategy(frame, plan)
    assert frame["shadow"]["different"]
    assert frame["shadow"]["expanded"] == [{"lap": 14, "tyre": "H"}]
    assert frame["holdingPlan"] and not frame.get("autoUpdate")
