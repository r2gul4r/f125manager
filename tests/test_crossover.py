"""Full schedule feasibility and same-frame weather response."""

import pytest

import f125_core
from demo_strategy import Plan
from live_timing import crossover_evidence
from strategy_calls import automatic_strategy


def evaluate(
    tyre="I",
    surface=2,
    stock=None,
    path=(),
    sectors=(),
    outlook=(),
    remaining=18,
    needs_change=False,
    signals=None,
    end=20,
):
    if stock is None:
        stock = [("H", 0, 30), ("W", 0, 30), ("I", 0, 30)]
    inputs = {
        "position": 1,
        "ahead": None,
        "behind": None,
        "recent": [],
        "warmup": [],
        "sectors": list(sectors),
        "teammate": None,
        "serviced_rivals": [],
    }
    fc = f125_core.race_forecast(
        [("ME", 0, tyre, 3, 80000, [])],
        0,
        (8, end),
        (surface, False, False),
        20000,
        [],
        (list(outlook), stock, [("ME", remaining)], None),
        serviced=not needs_change,
        accepted_stops=list(path),
        strategy_inputs=inputs,
        mandatory_changes=["ME"] if needs_change else [],
        directions=True,
    )
    for row in fc["plans"] + fc.get("weatherOptions", []) + [fc.get("basePlan")]:
        if row:
            row["stops"] = [{"lap": n, "tyre": t} for n, t in row["stops"]]
    fc["inventoryKnown"] = True
    if signals:
        fc["weatherEvidence"].update(signals)
    plan = Plan(
        tyre,
        tuple(path),
        {"measuredStints": 0, "automatic": True, "tyre": tyre, "lap": 4},
    )
    frame = {
        "player": 0,
        "cars": [{"tyre": tyre, "position": 1}],
        "lap": 8,
        "totalLaps": end,
        "fittedLife": remaining,
        "forecast": fc,
        "flag": "TRACK CLEAR",
        "observedStints": [],
    }
    automatic_strategy(frame, plan)
    return fc, frame


@pytest.mark.parametrize(("life", "missing"), [(3, 7), (10, 0), (15, 0)])
def test_replacements_checked_inside_lock(life, missing):
    fc, frame = evaluate(
        "M", 0, [("H", -100, life), ("S", -250, 14)], [(10, "H")], needs_change=True
    )
    assert fc["acceptedLifeShortfall"] == missing
    assert fc["acceptedAvailable"] == (missing == 0)
    assert bool(fc.get("acceptedMs")) == (missing == 0)
    if missing:
        assert fc["acceptedSetIssues"] == [(14, 20, "H", "life")]
        assert frame["updateReason"] == "inventory_or_rules"
        choice = next(r for r in fc["plans"] if r["id"] == frame["autoUpdate"])
        assert choice["stops"] and not choice["tyreIssues"]
    else:
        assert frame["holdingPlan"] and "autoUpdate" not in frame


def test_replacement_can_only_be_used_once_and_checks_all_legs():
    path = [(10, "H"), (15, "H")]
    fc, _ = evaluate("M", 0, [("H", 0, 15)], path)
    assert fc["acceptedSetIssues"] == [(16, 20, "H", "stock")]
    fc, _ = evaluate("M", 0, [("H", 0, 15), ("H", 0, 3)], path)
    assert fc["acceptedSetIssues"] == [(19, 20, "H", "life")]
    fc, _ = evaluate("M", 0, [("H", 0, 15), ("H", 0, 5)], path)
    assert fc["acceptedAvailable"]


def test_heavy_code_no_crossover_retains_inter_even_with_apparent_time_gain():
    fc, frame = evaluate()
    review = frame["weatherReview"]
    assert not fc["tactic"]["strong"] and "autoUpdate" not in frame
    assert review["reason"] == "crossover_unconfirmed"
    assert review["now"]["remainingMs"] < review["stay"]["remainingMs"]
    assert review["delay"]["stops"][0]["lap"] == 9


def test_confirmed_pace_needs_field_and_time_comparison():
    sectors = [("I", 1300), ("I", 1400), ("W", 0), ("W", 200)]
    fc, frame = evaluate(sectors=sectors)
    assert fc["weatherEvidence"]["sectorGainMs"] == 1250
    assert frame["autoUpdate"] == "C" and frame["updateReason"] == "weather"
    assert frame["weatherReview"]["now"]["stops"] == [{"lap": 8, "tyre": "W"}]
    _, frame = evaluate(sectors=sectors[:-1])
    assert "autoUpdate" not in frame
    _, frame = evaluate(end=11, sectors=sectors)
    assert frame["weatherReview"]["reason"] == "wait_advantage"
    assert "autoUpdate" not in frame


def test_short_shower_prices_second_stop_and_checks_both_groups():
    _, frame = evaluate(outlook=[(10, 1)])
    review = frame["weatherReview"]
    assert review["reason"] == "short_shower" and not review["box"]
    assert [s["tyre"] for s in review["now"]["stops"]] == ["W", "I"]
    _, frame = evaluate(
        sectors=[("I", 0), ("I", 10), ("W", 900), ("W", 850)],
        signals={"targetCars": 8, "visibleCars": 9},
    )
    assert frame["weatherReview"]["reason"] == "fitted_faster"
    assert "autoUpdate" not in frame


def test_marginal_future_rain_does_not_force_a_second_wet_stop():
    signal = {"setDeltaMs": {"I": -4200}}
    _, frame = evaluate(
        "M",
        1,
        stock=[("I", -4200, 14), ("W", 0, 15)],
        outlook=[(19, 2)],
        signals=signal,
    )
    assert frame["weatherReview"]["reason"] == "set_advantage"
    assert frame["weatherReview"]["now"]["stops"] == [{"lap": 8, "tyre": "I"}]
    _, frame = evaluate(
        "M",
        1,
        stock=[("I", -4200, 14), ("W", 0, 15)],
        outlook=[(11, 2)],
        signals=signal,
    )
    assert [s["tyre"] for s in frame["weatherReview"]["now"]["stops"]] == ["I", "W"]


def test_slower_available_wet_set_does_not_win_on_the_weather_code():
    _, frame = evaluate(
        "I", 2, stock=[("W", 593, 14)], signals={"setDeltaMs": {"W": 593}}
    )
    review = frame["weatherReview"]
    assert review["stay"]["remainingMs"] < review["now"]["remainingMs"]
    assert not review["box"]


def test_old_dry_pace_does_not_force_an_inter_to_wet_change():
    me = {
        "slot": 0,
        "pit": False,
        "compound": 7,
        "age": 6,
        "lap": 24,
        "splits": [29237, 34897],
        "stints": [(17, 18), (255, 7)],
        "slowLaps": list(range(15, 23)),
        "history": [(80000, [25524, 30726, 24000], 15)] * 22
        + [(96500, [28980, 34721, 32800], 15)],
    }
    assert not crossover_evidence({"player": 0}, [me], me, [], 2)["gripLoss"]


def test_dont_fit_the_old_wet_replacement_on_a_dry_track():
    fc, frame = evaluate("M", 0, path=[(8, "W")])
    assert fc["acceptedSurfaceRisk"] == [(9, 20, "W")]
    assert frame["updateReason"] == "weather"
    assert next(r for r in fc["plans"] if frame["autoUpdate"] == r["id"])["stops"] == []


def test_two_slow_sectors_or_slicks_in_standing_water_reopen_the_call():
    me = {
        "slot": 0,
        "pit": False,
        "compound": 7,
        "age": 6,
        "lap": 8,
        "splits": [34000, 30000, 0],
        "history": [(90000, [30000] * 3, 15)] * 7,
    }
    hidden = {"slot": 1, "pit": False, "compound": 8, "code": "RED", "lap": 8}

    def read():
        return crossover_evidence({"player": 0}, [me, hidden], me, ["RED"], 2)

    assert not read()["gripLoss"] and not read()["visibleCars"]
    me["splits"][1] = 34000
    assert read()["gripLoss"]
    _, frame = evaluate(end=11, signals=read())
    assert frame["weatherReview"]["reason"] == "grip_loss"
    assert frame["autoUpdate"] == "C"
    me["invalid"] = True
    assert not read()["gripLoss"]
    _, frame = evaluate(tyre="S", end=11)
    assert frame["weatherReview"]["reason"] == "slicks_in_standing_water"
    assert frame["autoUpdate"] == "C"
