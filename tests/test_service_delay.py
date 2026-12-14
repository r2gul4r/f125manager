"""Independent paired scenarios and decision tests. All times below are ms."""

import copy
from itertools import product
from math import prod

import pytest
from test_automatic_strategy import active, candidate, race, safety_car_window
from test_exit_forecast import car, setup

import exit_forecast
import f125_core
import rejoin_shadow
from strategy_calls import apply_strategy, neutral_pit_choice
from strategy_comparison import compare, delay_exposure


def brute(grid, player, samples):
    """Independent queue: sort arrivals and occupy each team's box in order."""
    cars = {c["slot"]: c for c in grid}
    rank_mass = [0.0] * len(grid)
    losses = [0.0] * len(grid)
    for flags in product((False, True), repeat=len(grid)):
        chance = prod(
            (c["pit"] if stop else 100 - c["pit"]) / 100
            for c, stop in zip(grid, flags, strict=True)
        )
        if not chance:
            continue
        stopping = {c["slot"] for c, f in zip(grid, flags, strict=True) if f}
        for early, late in samples:
            ready = {}
            times = {}
            for c in sorted(grid, key=lambda a: (a["eta"], a["order"])):
                s = c["slot"]
                if s not in stopping:
                    times[s] = c["gap"]
                    continue
                team = min(s, c["mate"]) if c["mate"] is not None else s
                begin = max(
                    ready.get(team, -(10**8)),
                    c["eta"] + c["before"] + (early if s == player else 0),
                )
                end = begin + c["work"] + c["penalty"] + c["after"]
                ready[team] = end + (late if s == player else 0)
                times[s] = ready[team] + 17000
            order = sorted(times, key=lambda s: (times[s], cars[s]["order"]))
            mine = cars[player]
            free = 17000 + sum(
                mine[key] for key in ("work", "before", "after", "penalty")
            )
            lost = sum(
                (times[s], cars[s]["order"]) >= (free, mine["order"])
                for s in order[: order.index(player)]
            )
            rank_mass[order.index(player)] += chance / len(samples)
            losses[lost] += chance / len(samples)
    return rank_mass, losses


def test_pairing_and_queue_correlation_agree_with_exhaustive_outcomes():
    grid = [
        car(0, -1800, 44, 1),
        car(1, 0, 100, 0),
        car(2, 20100, 19, 3),
        car(3, 22110, 32, 2),
        car(4, 21000, 60),
        car(5, 23000, 0),
    ]
    samples = [(0, 0), (0, 2700), (1250, 0), (1400, 2200)]
    before = copy.deepcopy(grid)
    mass, lost = brute(grid, 1, samples)
    for order in (grid, grid[::-1], grid[2:] + grid[:2]):
        probes, (mix, band, actual) = f125_core.exit_delay_risk(
            order, 1, 20000, 3000, samples
        )
        assert actual == pytest.approx(mass)
        assert band[0] <= mix[0] <= band[1]
        assert mix[1] == pytest.approx(sum(i * p for i, p in enumerate(lost)))
        assert mix[2] == pytest.approx(10**6 * sum(lost[1:]), abs=0.51)
        assert mix[3] == pytest.approx(10**6 * sum(lost[2:]), abs=0.51)
        for ms, probe in zip((0, 1000, 2000, 4000), probes, strict=True):
            _, independent = brute(grid, 1, [(0, ms)])
            assert probe[1] == pytest.approx(
                sum(i * p for i, p in enumerate(independent))
            )
            assert probe[2] == pytest.approx(10**6 * sum(independent[1:]), abs=0.51)
    assert before == grid


def test_pre_hold_overlaps_queue_but_service_and_release_do_not():
    # Mate occupies the box for another two seconds. Extra time before
    # work overlaps, but an extra second at release lets another car pass.
    grid = [
        car(0, -1000, 100, 1),
        car(1, 0, 100, 0),
        car(2, 21999, 0),
        car(3, 22500, 0),
    ]
    early, a = f125_core.exit_delay_risk(grid, 1, 20000, 3000, [(1000, 0)])
    _, b = f125_core.exit_delay_risk(grid, 1, 20000, 3000, [(0, 1000)])
    assert early[0] == a[0] == (3, 1.0, 1000000, 0)
    assert b[0] == early[1] == (4, 2.0, 1000000, 1000000)
    following = [car(0, 0, 100, 1), car(1, 400, 100, 0)]
    probes, empty = f125_core.exit_delay_risk(following, 0, 20000, 3000, [])
    assert all(p == (1, 0.0, 0, 0) for p in probes) and empty is None


def test_noisy_rival_median_subtraction_is_not_a_loss_probability():
    grid = [car(0, 0, 100), car(1, 20500, 65)]
    probes, _ = f125_core.exit_delay_risk(grid, 0, 20000, 3000, [])
    assert probes[0][0] == probes[1][0] == 1
    assert probes[1][1:] == pytest.approx((0.35, 350000, 0))


def test_full_field_and_invalid_inputs_fail_closed():
    grid = [car(i, 20000 + 70 * i, 50) for i in range(24)]
    grid[0] = car(0, 0, 100)
    probes, mix = f125_core.exit_delay_risk(grid, 0, 20000, 3000, [(0, 500)] * 24)
    assert sum(mix[2]) == pytest.approx(1)
    assert probes[0][0] == 1 and probes[2][2] > 990000
    with pytest.raises(ValueError):
        f125_core.exit_delay_risk(grid, 0, 20000, 3000, [(0, 0)] * 25)
    with pytest.raises(ValueError):
        f125_core.exit_delay_risk(grid, 0, 20000, 3000, [(30000, 40000)])
    with pytest.raises(ValueError):
        f125_core.exit_delay_risk([dict(grid[0], phase=2)], 0, 20000, 3000, [])


def test_previous_services_remain_paired_and_private_or_broken_rows_are_excluded():
    raw, _ = setup()
    cars = raw["cars"]
    cars.extend(dict(cars[0], slot=s, position=s + 1) for s in range(3, 7))
    for c in cars:
        c["laneSamples"] = [(2500, (0, 500))]
    cars[0]["laneSamples"].extend([(5000, (0, 900)), (2300, (0, 800)), (2500, None)])
    cars[1]["laneSamples"] = [(4000, (600, 800))]
    cars[4].update(tyreDataPublic=False, laneSamples=[(5500, (0, 3000))])
    cars[5].update(laneSamples=[(6000, None)])
    cars[6].update(result=4, laneSamples=[(5400, (0, 500))])
    ref = exit_forecast.Reference(2500, 0, 500, 5000, 3, {})
    data = exit_forecast.delay_samples(raw, cars, ref)
    assert data.count == 4
    assert data.excess == ((0, 0), (0, 0), (0, 100), (600, 1800))
    cars[1]["tyreDataPublic"] = False
    assert not exit_forecast.delay_samples(raw, cars, ref).excess
    assert exit_forecast.strategy_delays(raw, cars, cars[0]) is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("epoch", 2),
        ("paused", True),
        ("handoff", True),
        ("spectating", True),
        ("safety", 1),
        ("weather", 4),
        ("uid", "88"),
        ("recordingId", "other"),
        ("laneClockMs", 11201),
        ("timingFrame", 440),
    ],
)
def test_preview_does_not_leak_to_other_sessions_or_stale_frames(
    tmp_path, field, value
):
    raw, _ = setup()
    obs = rejoin_shadow.Observer(tmp_path / "test.db")
    # Simulate a fresh live quote without depending on a database fixture.
    obs._approach = (exit_forecast.context(raw, "live"), 441, 10000, 9, 4, 7)
    assert obs.delay_preview(raw)["plusTwo"] == 7
    assert obs.delay_preview({**raw, field: value}) is None
    raw["cars"][0]["pit"] = True
    assert obs.delay_preview(raw) is None


def test_extra_time_becomes_a_guard_only_if_the_new_path_is_exposed():
    frame = race()
    frame["strategyError"] = {"paceMs": 100, "paceTail": 300}
    held = [{"lap": 14, "tyre": "H"}]
    move = candidate("B", [(13, "H")], 90700)
    bounds = [[91000] * 5]
    fc = frame["forecast"]
    assert compare(frame, [move], held, 91400, bounds)[0]["change"]
    fc.update(delayContext=(0, 4), acceptedDelays=[(0, 0, 0)] * 3 + [(2100, 0, 2100)])
    move["serviceDelays"] = [(0, 0, 0)] * 3 + [(2100, 2, 2100)]
    # Already recovered, no additional net time cost.
    same, _ = compare(frame, [move], held, 91400, bounds)
    assert same["delayRisk"]["guardMs"] == 0 and same["change"]
    move["serviceDelays"][-1] = (2100, 2, 5100)
    stopped, _ = compare(frame, [move], held, 91400, bounds)
    assert stopped["delayRisk"]["guardMs"] == 750
    assert stopped["withoutDelay"]["change"] and not stopped["change"]
    assert stopped["thresholdMs"] == 850 and stopped["delayRisk"]["attackLoss"] == 0.5
    assert stopped["gainMs"] == 700 and stopped["delayRisk"]["appliedMs"] == 750
    # The optimistic tail cannot improve by assigning a larger delay.
    assert stopped["attackRanks"] == [2] * 5
    assert delay_exposure(fc, held, dict(move, serviceDelays=None)) is None


@pytest.mark.parametrize("shock,debit", [(400, 0), (1200, 700)])
def test_extra_service_does_not_pay_measured_exit_margin_twice(shock, debit):
    frame = race()
    frame["strategyError"] = {
        "paceMs": 300,
        "paceTail": 400,
        "exitMs": 400,
        "exitTail": 500,
    }
    frame["forecast"].update(delayContext=(0, 4))
    move = candidate("B", [(10, "H")], 88000)
    move["serviceDelays"] = [(shock, 1, shock)] * 4
    result, _ = compare(frame, [move], [], 92000, [[91000] * 5])
    assert result["delayRisk"]["appliedMs"] == debit
    assert result["thresholdMs"] == 500 + debit
    assert result["gainMs"] == 4000 and result["change"]


def test_queue_does_not_penalise_a_later_stop_with_no_extra_rank_loss():
    frame = race()
    fc = frame["forecast"]
    fc.update(delayContext=(2000, 4), acceptedDelays=[(1000, 0, 1000)] * 4)
    move = candidate("B", [(14, "H")], 90000)
    move["serviceDelays"] = [(1000, 0, 1300)] * 4
    assert not delay_exposure(fc, [{"lap": 13, "tyre": "H"}], move)["guardMs"]


def test_two_good_neutral_options_are_ranked_after_delay_and_traffic():
    frame, now, wait = safety_car_window("SC")
    other = candidate("Late", [(10, "M")], 89500)
    # The faster nominal option loses 1.2s more in traffic.
    now.update(remainingMs=89000, serviceDelays=[(500, 1, 1700)] * 4)
    other.update(scenarioRanks=[1] * 5, serviceDelays=[(500, 0, 500)] * 4)
    wait["serviceDelays"] = [(500, 0, 500)] * 4
    fc = frame["forecast"]
    fc.update(delayContext=(0, 4), acceptedDelays=[(500, 0, 500)] * 4)
    fc["neutralOptions"].append(other)
    assert neutral_pit_choice(frame, [{"lap": 13, "tyre": "H"}]) == other


@pytest.mark.parametrize("flag", ["SC", "VSC"])
def test_confirmed_queue_can_block_marginal_neutral_call_but_not_a_big_gain(flag):
    frame, now, wait = safety_car_window(flag)
    plan = active(((13, "H"),))
    plan.evidence["flag"] = flag
    now["serviceDelays"] = [(3000, 2, 3500)]
    wait["serviceDelays"] = [(0, 0, 0)]
    frame["forecast"].update(delayContext=(3000, 0), acceptedDelays=[(0, 0, 0)])
    fresh = copy.deepcopy(frame)
    apply_strategy(frame, plan)
    assert "autoUpdate" not in frame
    assert frame["neutralDelayCheck"]["blocked"]
    fresh["forecast"]["neutralOptions"][0]["remainingMs"] = 84000
    apply_strategy(fresh, plan)
    assert fresh["updateReason"] == "neutral_pit"


@pytest.mark.parametrize("flag", ["SC", "VSC"])
def test_missed_stop_repair_respects_delay_but_still_pits_when_there_is_no_wait(flag):
    frame, now, wait = safety_car_window(flag)
    fc = frame["forecast"]
    fc["basePlan"] = candidate("Base", [(13, "H")], 95000)
    fc["basePlan"].update(scenarioRanks=[2] * 5, serviceDelays=[(0, 0, 0)])
    now["serviceDelays"] = [(3000, 2, 3500)]
    wait["serviceDelays"] = [(0, 0, 0)]
    fc.update(delayContext=(3000, 0), acceptedDelays=[(0, 0, 0)])
    fc["plans"][0].update(
        remainingMs=90000, scenarioRanks=[1] * 5, serviceDelays=now["serviceDelays"]
    )
    urgent = copy.deepcopy(frame)
    urgent["forecast"].update(
        plans=urgent["forecast"]["plans"][:1], basePlan=None, neutralOptions=[now],
        acceptedAvailable=False,
    )
    urgent["fittedLife"] = 0
    apply_strategy(urgent, active(((9, "H"),)))
    assert urgent.get("autoUpdate") == "A"
    apply_strategy(frame, active(((9, "H"),)))
    assert frame["neutralDelayCheck"]["blocked"]
    committed = next(p for p in fc["plans"] if p["id"] == frame["autoUpdate"])
    assert committed["stops"][0]["lap"] > 10


def projected(delay=None, change=0):
    stock = [("H", 0, 25), ("M", 0, 25)]
    field = [
        ("ME", 0, "M", 4, 90000, []),
        ("RIV", 20750, "H", 4, 90300, []),
        ("CAR", 21600, "H", 4, 90200, []),
    ]
    return f125_core.race_forecast(
        field,
        0,
        (5, 20),
        (0, False, False),
        20000,
        [],
        ([], stock, [(c, 18) for c, *_ in field], None),
        ([(c, stock, 0, False, False, None, []) for c, *_ in field], None),
        quick_losses=[[(20000 + change, 0), (25200 + change, 0)], None],
        accepted_stops=[(5, "H")],
        mandatory_changes=["ME"],
        directions=True,
        explore=True,
        delay_inputs=delay,
    )


def test_race_projection_matches_rerunning_the_physical_stop_with_a_later_release():
    ms = [0, 1000, 2000, 4000]
    fc = projected((0, [(0, t) for t in ms]))
    old = projected()
    assert fc["acceptedMs"] == old["acceptedMs"]
    exact = next(r for r in fc["searchOptions"] if r["stops"] == [(5, "H")])
    assert exact["serviceDelays"] == fc["acceptedDelays"]
    assert sum(exact["timeCostsMs"].values()) == fc["acceptedMs"]
    for shock, lost, extra in fc["acceptedDelays"]:
        measured = projected(change=shock)
        again = next(r for r in measured["searchOptions"] if r["stops"] == [(5, "H")])
        assert (
            again["rejoinTraffic"]["positions"][0]
            == exact["rejoinTraffic"]["positions"][0] + lost
        )
        assert measured["acceptedMs"] == fc["acceptedMs"] + extra
    assert fc["acceptedDelays"][2][1] == 2
    assert fc["acceptedDelays"][2][2] > 2000
    # One queue on the current lap, and never charged again on the next.
    fc = projected((2000, [(1200, 0), (0, 1200), (0, 0), (2500, 0)]))
    assert [d[0] for d in fc["acceptedDelays"]] == [2000, 3200, 2000, 2500]
    later = next(r for r in fc["searchOptions"] if r["stops"][0][0] == 6)
    assert [d[0] for d in later["serviceDelays"]] == [1200, 1200, 0, 2500]
    with pytest.raises(ValueError):
        projected((1000, [(0, 0)] * 3))


def test_same_race_teammate_signal_only_and_no_charge_for_hidden_or_stale_timers():
    raw, _ = setup()
    mine, mate, _ = raw["cars"]
    mine.update(position=2, raceGapMs=1000)
    mate.update(position=1, teamKey=mine["teamKey"], raceGapMs=0)
    assert exit_forecast.strategy_delays(raw, raw["cars"], mine) is None
    mate.update(driverStatus=2)
    assert exit_forecast.strategy_delays(raw, raw["cars"], mine) == (1500, ())
    for overrides in (
        {"paused": True},
        {"epoch": 2, "timingFrame": 442},
        {"safety": 1},
        {"handoff": True},
    ):
        assert (
            exit_forecast.strategy_delays({**raw, **overrides}, raw["cars"], mine)
            is None
        )
    mate.update(
        driverStatus=4, tyreDataPublic=False, laneProgress=(100, 0, False, (0, 0))
    )
    assert exit_forecast.strategy_delays(raw, raw["cars"], mine) is None
