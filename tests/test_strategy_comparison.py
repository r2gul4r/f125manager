from test_automatic_strategy import active, candidate, race

import f125_core
import strategy_comparison
from strategy_calls import apply_strategy, observed
from strategy_comparison import compare, margin


def test_partial_unit_sample_uses_full_measured_error():
    full = {"paceMs": 3700, "paceTail": 5000}
    hold, attack = ((15, "H"),), ((14, "H"),)
    assert margin({**full, "unitPaceMs": 40}, hold, attack, 25) == margin(
        full, hold, attack, 25
    )


def test_missing_calibration_skips_unusable_exposure(monkeypatch):
    def unused(*args):
        raise AssertionError("Unpriced paths do not need per-lap exposure")

    monkeypatch.setattr(strategy_comparison, "exposure", unused)
    assert margin({}, ((13, "H"),), ((14, "H"),), 28) is None
    assert margin({"paceMs": 10, "paceTail": 30}, ((13, "H"),), (), 28) is None


def test_display_audit_matches_separate_ranking_without_double_pricing(monkeypatch):
    frame = race()
    frame["strategyError"] = {"paceMs": 100, "paceTail": 300}
    hold = [{"lap": 15, "tyre": "H"}]
    args = (hold, 95000, [[91000] * 5])
    seen = []

    def priced(*params):
        seen.append(params[2])
        return margin(*params)

    monkeypatch.setattr(strategy_comparison, "margin", priced)
    for shown_ms, hidden_ms in ((89000, 87000), (87000, 89000), (95000, 96000), (95000, 87000)):
        shown = candidate("B", [(12, "H")], shown_ms)
        hidden = candidate("option-2", [(14, "H")], hidden_ms)
        original, _ = compare(frame, [shown], *args)
        expected = original["attackStops"] if original.get("change") else hold
        seen.clear()
        audit = {}
        result, _ = compare(frame, [shown, hidden, shown], *args, display_audit=audit)
        assert len(seen) == len(set(seen)) == 2
        expanded = result["attackStops"] if result.get("change") else hold
        assert audit == {
            "expanded": expanded, "restricted": expected, "different": expanded != expected,
            "expandedCount": 2, "restrictedCount": 1,
        }


def test_search_changes_later_pits_preserves_set_capacity_and_prices_the_incumbent():
    sets = [("H", 300, 16), ("S", -200, 7), ("M", 0, 8)]
    field = [("ME", 0, "M", 4, 90000, []), ("RIV", 500, "H", 4, 91000, [])]
    obs = [(c, sets, 0, False, False, None, []) for c, *_ in field]
    fc = f125_core.race_forecast(
        field,
        0,
        (5, 20),
        (0, False, False),
        20000,
        [],
        ([], sets, [("ME", 9), ("RIV", 18)], None),
        (obs, None),
        accepted_stops=[(9, "H"), (16, "S")],
        mandatory_changes=["ME"],
        directions=True,
        explore=True,
    )
    rows = fc["searchOptions"]
    paths = {tuple(r["stops"]): r for r in rows}
    assert len(rows) == len(paths) > 3
    assert ((9, "H"), (15, "S")) in paths and ((9, "H"),) in paths
    assert ((9, "H"), (16, "S")) in paths and () not in paths
    assert paths[((9, "H"), (16, "S"))]["remainingMs"] == fc["acceptedMs"]
    for path, row in paths.items():
        assert not row["tyreIssues"] and row["compoundRuleMet"] and path[0][0] <= 13
        assert len({t for _, t in path}) == len(path)
        assert sum(row["timeCostsMs"].values()) == row["remainingMs"]


def test_shared_loss_cancels_without_assuming_an_extra_service_is_free():
    errors = {"unitPaceMs": 200, "unitTailMs": 900, "paceMs": 4000, "paceTail": 18000}
    first = ((13, "H"),)
    shifted = margin(errors, first, ((14, "H"),), 30)
    assert 200 < shifted[0] < 1000 and shifted[2] == 1 and shifted[-1] == 0
    assert margin(errors, first, ((14, "H"),), 30, True) is None
    assert margin(errors, first, ((12, "S"), (22, "H")), 30) is None
    assert margin(dict(errors, exitMs=5000, exitTail=10000), first, (), 30)[0] > 5000


def test_unpriced_extra_stop_cannot_beat_evidenced_shift():
    frame = race()
    frame["strategyError"] = {"paceMs": 100, "paceTail": 300}
    rows = [
        candidate("A", [(16, "H")], 89000),
        candidate("C", [(12, "S"), (19, "H")], 76000),
    ]
    result, pick = compare(
        frame, rows, [{"lap": 15, "tyre": "H"}], 95000, [[91000] * 5]
    )
    assert result["change"] and pick["id"] == "A" and result["pricedOptions"] == 1
    assert result["thresholdMs"] == 100
    assert result["evaluatedOptions"] == 2


def test_single_slow_lap_does_not_extrapolate_16_laps_of_fade():
    def projected(samples, slope):
        sets = [("S", -700, 12)]
        return f125_core.race_forecast(
            [("ME", 0, "H", 3, 67585, samples)],
            0,
            (21, 36),
            (0, False, False),
            16000,
            [],
            ([], sets, [("ME", 20)], None),
            (
                [("ME", sets, 0, False, False, None, [("H", slope, len(samples) - 1)])],
                None,
            ),
            accepted_stops=[],
            directions=True,
            serviced=True,
            explore=True,
        )

    flat = projected([(1, 67585), (2, 67585)], 0)
    slide = projected([(1, 66432), (2, 67585)], 1153)
    trend = projected([(0, 65500), (1, 66432), (2, 67585)], 1043)
    assert slide["acceptedMs"] == flat["acceptedMs"] < trend["acceptedMs"]
    assert trend["acceptedReferenceMs"] == flat["acceptedReferenceMs"]
    steady = projected([(0, 66700), (1, 67100), (2, 67500), (3, 67900)], 400)
    noisy = projected([(0, 66500), (1, 67510), (2, 67400), (3, 67500)], 100)
    assert steady["acceptedReferenceMs"] > noisy["acceptedReferenceMs"]
    assert steady["acceptedReferenceMs"] == steady["acceptedMs"]


def test_extra_service_must_win_even_without_the_optimistic_set_delta():
    frame = race()
    frame["strategyError"] = {
        "paceMs": 100,
        "paceTail": 500,
        "exitMs": 500,
        "exitTail": 600,
    }
    row = {**candidate("C", [(14, "S"), (21, "S")], 77000), "referenceMs": 98000}
    hold = [{"lap": 16, "tyre": "H"}]
    result, _ = compare(frame, [row], hold, 96000, [[91000] * 5], 94000)
    assert not result["change"] and result["extraServiceReferenceGainMs"] == -4000
    row["referenceMs"] = 78000
    assert compare(frame, [row], hold, 96000, [[91000] * 5], 94000)[0]["change"]


def test_sc_lapsed_call_does_not_first_commit_an_unnecessary_delayed_stop():
    from test_automatic_strategy import safety_car_window

    frame, now, _ = safety_car_window("SC")
    frame["forecast"].update(
        basePlan=now,
        acceptedAvailable=False,
        acceptedMs=None,
        searchOptions=[
            {**candidate("option-1", [(13, "H")], 95000), "scenarioRanks": [2] * 5}
        ],
    )
    apply_strategy(frame, active(((9, "H"),)))
    assert frame["updateReason"] == "neutral_pit"
    assert frame["forecast"]["plans"][2]["stops"] == now["stops"]


def test_postponement_waits_for_fresh_gaps_but_same_lap_sc_opportunity_never_waits():
    from types import SimpleNamespace

    from race_strategy import settle_recovery

    store = SimpleNamespace(recovery_pending=None)

    def review(ms, action="missed_stop", session="1/0"):
        f = race()
        f.update(
            session=session,
            flag="SC",
            updateReason=action,
            autoUpdate="B",
            _reviewReady=True,
        )
        settle_recovery(store, f, ms)
        return f

    assert review(100)["holdReason"] == "confirm_delay"
    assert not review(100).get("autoUpdate")
    assert not review(500).get("_reviewReady")
    assert review(900)["autoUpdate"] == "B"
    assert review(900)["autoUpdate"] == "B"  # server recheck before commit
    assert not review(900, session="1/1").get("autoUpdate")
    assert review(901, "neutral_pit", session="1/1")["autoUpdate"] == "B"
    assert store.recovery_pending is None


def test_drifting_forecast_cannot_move_an_accepted_crossover_every_lap():
    frame = race()
    plan = active(((18, "I"),))
    plan.evidence.update(observed(frame))
    frame["cars"][0]["position"] = 3
    frame["strategyError"] = {"paceMs": 200, "paceTail": 600}
    frame["forecast"].update(
        acceptedAvailable=True,
        acceptedMs=99000,
        rankBoundaries=[[91000] * 5],
        searchOptions=[candidate("option-0", [(19, "I")], 78000)],
    )
    apply_strategy(frame, plan)
    assert not frame.get("autoUpdate") and frame["holdReason"] == "awaiting_crossover"


def test_option_outside_abc_needs_fresh_information_and_cannot_bypass_lock():
    for first in (17, 13):
        frame = race()
        plan = active(((first, "H"),))
        plan.evidence.update(observed(frame))
        frame["cars"][0]["position"] = 3
        frame["strategyError"] = {"paceMs": 100, "paceTail": 300}
        extra = candidate("option-0", [(14, "H")], 88000)
        invalid = {
            **candidate("option-1", [(15, "H")], 70000),
            "compoundRuleMet": False,
        }
        frame["forecast"].update(
            acceptedAvailable=True,
            acceptedMs=97000,
            rankBoundaries=[[91000] * 5],
            searchOptions=[extra, invalid],
        )
        apply_strategy(frame, plan)
        if first == 13:
            assert (
                not frame.get("autoUpdate") and frame["holdReason"] == "notice_locked"
            )
        else:
            assert (
                frame["autoUpdate"] == "B" and frame["updateReason"] == "position_gain"
            )
            assert frame["forecast"]["plans"][1]["stops"] == extra["stops"]
