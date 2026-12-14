from copy import deepcopy

import pytest

import f125_core
from demo_strategy import Plan
from gp_advisor import GpAdvisor
from strategy_calls import accepted, apply_strategy


def duel(
    *,
    stopped=False,
    rival_pace=75400,
    delta=-2000,
    warm=0,
    surface=0,
    outlook=(),
    flag=False,
    sectors=(),
    rival_life=1,
    serviced=False,
    mate=False,
    position=4,
    committed=None,
    directions=False,
):
    stock = [("H", delta, 32), ("I", 100, 32), ("W", 100, 32)]
    field = [
        ("RIV", 19900 if stopped else 0, "M", 9, rival_pace, []),
        ("ME", 1500 if stopped else 600, "M", 9, 75200, []),
    ]
    obs = [
        (
            r[0],
            stock if r[0] == "ME" else [],
            0,
            False,
            mate and r[0] == "RIV",
            None,
            [],
        )
        for r in field
    ]
    inputs = {
        "position": position,
        "ahead": None if stopped else "RIV",
        "behind": "RIV" if stopped else None,
        "recent": ["RIV"] if stopped or mate else [],
        "warmup": [("H", warm)],
        "sectors": list(sectors),
        "teammate": "RIV" if mate else None,
        "serviced_rivals": ["RIV"] if serviced else [],
    }
    return f125_core.race_forecast(
        field,
        1,
        (9, 20),
        (surface, False, flag),
        20000,
        [],
        (list(outlook), stock, [("RIV", rival_life), ("ME", 2)], None),
        (obs, None),
        strategy_inputs=inputs,
        accepted_stops=committed,
        directions=directions,
    )


def test_direction_candidates_straddle_the_visible_rivals_stop():
    result = duel(directions=True, rival_life=4)
    target, at = result["directionTarget"]
    plans = {p["id"]:p for p in result["plans"]}
    assert target == "RIV"
    assert plans["B"]["stop"][0] < at < plans["A"]["stop"][0]
    assert not plans["C"]["directionAvailable"]  # Only one suitable dry set left.


def test_mandatory_crossover_updates_only_after_a_direction_is_selected():
    dry = Plan("M", ((15, "H"),))
    frame = {"session":"123/1","lap":9,"player":0,"cars":[{"tyre":"M"}],"directionMode":True,
             "forecast":{"acceptedAvailable":True,"inventoryKnown":True,"recommended":"A",
                         "tactic":{"kind":"weather_change","target":"","strong":True,"at":9,"tyre":"I"},
                         "plans":[{"id":"A","directionAvailable":False,"stops":dry.wire()["stops"]},
                                  {"id":"C","directionAvailable":True,"stops":[{"lap":9,"tyre":"I"}]}]}}
    apply_strategy(frame,dry)
    assert "autoUpdate" not in frame
    frame["activeDirection"] = "A"
    apply_strategy(frame,dry)
    assert frame["autoUpdate"] == "A"
    assert frame["forecast"]["plans"][0]["stops"] == [{"lap":9,"tyre":"I"}]


def test_compare_actual_pit_and_late_cover_at_same_boundary():
    call = duel()["tactic"]
    assert call["kind"] == "undercut"
    # Both drive lap 9 on mediums. At the end of 10 the early stopper
    # has driven one fresh lap, and the driver who waits has driven none.
    assert call["comparisons"][0] == (10, 1890, -200)
    assert all(now > max(0, wait) for _, now, wait in call["comparisons"])
    over = duel(stopped=True, rival_pace=76900, delta=-900, warm=3000)["tactic"]
    assert over["kind"] == "overcut" and over["at"] == 10
    assert (
        len(over["comparisons"]) == 1
        and over["comparisons"][0][2] > over["comparisons"][0][1]
    )
    assert "already stopped" in over["speech"]


def test_no_invented_rival_stop_and_warmup_can_remove_undercut():
    assert "tactic" not in duel(rival_life=40, serviced=True)
    assert duel(warm=2800)["tactic"]["kind"] == "hold_track_position"
    assert not duel(rival_life=9)["tactic"]["strong"]


@pytest.mark.parametrize(
    ("kwargs", "kind", "tyre"),
    [
        ({"surface": 1}, "weather_change", "I"),
        ({"surface": 2}, "weather_change", "W"),
        ({"surface": 1, "outlook": [(10, 0)]}, "weather_bridge", "H"),
        ({"outlook": [(11, 1)]}, "weather_bridge", "I"),
        ({"flag": True}, "neutral_stop", "H"),
        ({"mate": True}, "avoid_double_stack", "H"),
        (
            {
                "surface": 1,
                "sectors": [("M", -100), ("S", -200), ("I", 1000), ("I", 900)],
            },
            "weather_pace_hold",
            "I",
        ),
    ],
)
def test_conditions_change_the_call(kwargs, kind, tyre):
    call = duel(**kwargs)["tactic"]
    assert (call["kind"], call["tyre"]) == (kind, tyre)


def test_accepted_state_survives_reconnect_and_requires_a_changed_observation(tmp_path):
    plan = Plan("M", ((15, "H"),))
    frame = {
        "session": "1/0",
        "player": 0,
        "lap": 9,
        "totalLaps": 20,
        "weather": {"surface": "Dry"},
        "flag": "TRACK CLEAR",
        "cars": [{"code": "ME", "tyre": "M", "gapMs": 500}],
        "forecast": {
            "recommended": "B",
            "plans": [
                {"id": "A", "stops": plan.wire()["stops"]},
                {"id": "B", "stops": [{"lap": 9, "tyre": "H"}]},
            ],
        },
    }
    saved = accepted(plan, frame)
    db = GpAdvisor(tmp_path)
    db.commit("live/test", "1/0", saved, decision=(9, 100, "A"))
    restored, _ = GpAdvisor(tmp_path).selection("live/test", "1/1", 9, 200)
    assert restored.evidence == saved.evidence
    view = deepcopy(frame)
    apply_strategy(view, restored)
    assert view["strategyCall"] is None and view["forecast"]["recommended"] == "A"
    view = deepcopy(frame)
    view["flag"] = "VSC"
    view["forecast"]["tactic"] = duel(flag=True)["tactic"]
    apply_strategy(view, restored)
    # A VSC alone cannot replace an explicitly accepted schedule.
    assert view["strategyCall"] is None and restored.stops == ((15, "H"),)
    view["forecast"].update(
        acceptedMs=100000,
        acceptedAvailable=True,
        inventoryKnown=True,
        rankBoundaries=[[99000] * 5, [99500] * 5, [100500] * 5],
    )
    view["forecast"]["plans"][1].update(
        attackMs=98000, responseRanksAtMs=view["forecast"]["rankBoundaries"]
    )
    view["strategyError"] = {
        "paceMs": 1000,
        "exitMs": 400,
        "paceTail": 4000,
        "exitTail": 500,
    }
    apply_strategy(view, restored)
    assert not view["holdingPlan"] and view["forecast"]["recommended"] == "B"
    assert view["strategyCall"]["evidence"] == "flag_changed"
    assert "gain 2 or lose 1" in view["strategyCall"]["speech"]
    assert restored.stops == ((15, "H"),)
    view["forecast"]["plans"][0].update(
        attackMs=100000, responseRanksAtMs=view["forecast"]["rankBoundaries"]
    )
    apply_strategy(view, accepted(Plan("M", ((9, "H"),)), view))
    assert view["holdingPlan"] and view["strategyCall"] is None


@pytest.mark.parametrize("position", [2, 3, 7, 20])
def test_attack_candidates_at_any_position_and_price_the_exact_committed_path(position):
    exact = duel(position=position, committed=[(10, "H"), (14, "I")])
    one = duel(position=position, committed=[(10, "H")])
    assert exact["tactic"]["kind"] == "undercut"
    assert exact["acceptedMs"] != one["acceptedMs"]
    assert all("attackMs" in p for p in exact["plans"])
    assert exact["acceptedAvailable"]


def test_measured_error_is_strict_and_upside_can_outweigh_downside():
    bounds = [[99500] * 5, [99000] * 5, [100500] * 5]

    def compare(ms, errors):
        return f125_core.compare_attack(100000, bounds, [("Box", ms, 1)], errors)

    assert not compare(99000, (1000, 400, 4000, 500))["change"]
    assert not compare(98000, None)["change"]
    result = compare(98000, (1000, 400, 4000, 500))
    assert result["change"] and result["upside"] == 2 and result["downside"] == 1
    assert result["holdRanks"] == [3] * 5 and result["attackRanks"][2] == 1
    assert not f125_core.compare_attack(
        100000, [], [("Box", 80000, 1)], (100, 100, 200, 200)
    )["change"]
    assert not f125_core.compare_attack(
        20000, [[11000] * 5], [("Box", 10900, 1)], (1000, 100, 1000, 100)
    )["change"]


def test_prior_excludes_own_uid_and_future_recordings(monkeypatch):
    import strategy_error

    monkeypatch.setattr(
        strategy_error,
        "profiles",
        lambda: (
            ("own", 10, "context", 3, 3, 8000, 9000),
            ("future", 100, "context", 3, 3, 6000, 7000),
            ("old", 5, "context", 3, 3, 400, 600),
            ("older", 4, "context", 3, 3, 100, 200),
        ),
    )
    strategy_error.prior.cache_clear()
    try:
        assert strategy_error.prior("own", 100, "context", 3, 3) == (
            400,
            600,
            2,
            "track",
        )
        assert strategy_error.prior("own", 5, "context", 3, 3)[0] is None
    finally:
        strategy_error.prior.cache_clear()
