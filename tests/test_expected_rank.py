"""Decision-time probability checks, independent of any recorded finishing order."""

import json
from statistics import pstdev
from unittest.mock import patch

import pytest
from test_automatic_strategy import active, candidate, race, safety_car_window
from test_rival_engine import simulate

import f125_core
from live_timing import rain_window, running_pace, strategy_paces
from strategy_calls import apply_strategy, observed, recovery_choice
from strategy_comparison import clears_error, compare
from strategy_trace import audit_evidence

# P3 on the old plan. A can take P2, stay P3, or fall to P5.
LIMITS = [[70_000, 89_000, 110_000, 120_000]] * 3
HOLD = [90_000] * 3
ATTACK = [88_000, 90_000, 121_000]


def case(probs=(0.75, 0.20, 0.05)):
    f = race()
    f["strategyError"] = {
        "paceMs": 100,
        "paceTail": 500,
        "exitMs": 300,
        "exitTail": 500,
    }
    fc = f["forecast"]
    fc.update(
        _rankCases=(probs, LIMITS),
        _holdTimes=HOLD,
        acceptedExpectation={"rank": 3, "timeMs": 90_000},
        rankModel={"draws": 3},
        acceptedMs=90_000,
        acceptedAvailable=True,
        rankBoundaries=[[ms] * 5 for ms in LIMITS[0]],
        reactionDrivers={13: [("FRONT", -800, [16, 14, 16, 14, 17, 16])]},
        acceptedReactions=([3] * 6, [0] * 6),
        searchOptions=[],
    )

    def make(name, path, times):
        result = candidate(name, path, times[0])
        ev = f125_core.score_rank_options(fc["_rankCases"], HOLD, [(times, 100)])[0]
        result.update(
            _finishTimes=times,
            responseRanksAtMs=fc["rankBoundaries"],
            expectation={"rank": ev["attackRank"], "timeMs": 90_000 - ev["timeGainMs"]},
            scenarioRanks=[3] * 5,
            reactions=([2, 5, 2, 5, 2, 2], [0] * 6),
        )
        return result

    a = make("A", [(13, "H")], ATTACK)
    b = make("B", [(14, "H")], [89_100, 71_000, 71_000])
    fc.update(plans=[a, b], basePlan=make("Base", [(15, "H")], HOLD))
    return f, a, b


def choose(f, rows):
    fc = f["forecast"]
    return compare(
        f, rows, [{"lap": 15, "tyre": "H"}], fc["acceptedMs"], fc["rankBoundaries"]
    )


def test_standing_start_only_affects_the_live_gap_before_flying_data():
    raw = {"length": 5000}
    launch = [
        {"slot": i, "lap": 2, "lastMs": t, "distance": 0, "pit": 0}
        for i, t in enumerate([90_000, 94_000, 101_000])
    ]
    times, evidence = strategy_paces(launch, raw, {i: set() for i in range(3)})
    assert times == [(94_000, False)] * 3
    assert evidence == {"cars": 3, "referenceMs": 94_000, "flyingCars": 0}
    assert running_pace(launch[-1], 5000) == (101_000, False)
    launch[0]["launchDeltaMs"] = -3200
    launch[1].update(lap=3, lastMs=87_200)
    times, evidence = strategy_paces(launch, raw, {i: set() for i in range(3)})
    assert times == [(86_800, True), (87_200, False), (87_000, False)]
    assert evidence["flyingCars"] == 2


def test_pit_or_invalid_lap_cannot_restore_the_launch_as_normal_pace():
    history = [
        (ms, [], int(n != 4))
        for n, ms in enumerate([96_000, 86_000, 87_000, 77_000, 110_000, 102_000], 1)
    ]
    player = {
        "slot": 0,
        "lap": 7,
        "lastMs": 102_000,
        "history": history,
        "slowLaps": [2, 3],
    }
    cars = [player, {"slot": 1, "lap": 7, "lastMs": 85_000}, {"slot": 2, "lap": 1}]
    blocked = {0: {5, 6}, 1: set(), 2: set()}
    times, source = strategy_paces(cars, {"length": 5000}, blocked)
    assert times == [(85_000, False), (85_000, False), (0, False)]
    assert source == {"cars": 1, "referenceMs": 85_000, "flyingCars": 1}
    player["slowLaps"] = [2]
    times, source = strategy_paces(cars, {"length": 5000}, blocked)
    assert times[0] == (87_000, False) and source is None


def test_expected_gain_beats_faster_time_and_larger_single_loss():
    f, a, b = case()
    assert b["expectation"]["timeMs"] < a["expectation"]["timeMs"]
    for rows in ([a, b], [b, a], [a, a, b]):
        decision, winner = choose(f, rows)
        assert winner == a and decision["change"]
        assert decision["rivalResponses"]["stressOnly"]
        assert not decision["rivalResponses"]["blocked"]
        ev = decision["expected"]
        assert ev["holdRank"] == pytest.approx(3)
        assert ev["attackRank"] == pytest.approx(2.35)
        assert ev["gain"] == pytest.approx(0.65)
        assert ev["gainAfterError"] == pytest.approx(0.65)
        assert ev["placesWon"] == pytest.approx(0.75)
        assert ev["placesLost"] == pytest.approx(0.10)
        assert [
            ev[k + "Probability"] for k in ("gain", "same", "loss")
        ] == pytest.approx([0.75, 0.20, 0.05])
        assert decision["evaluatedOptions"] == 2
        assert decision["bestEligibleGain"] == pytest.approx(0.65)
        assert audit_evidence({"decisionComparison": decision})["expected"] == ev


def test_more_wins_than_losses_can_still_be_a_bad_bet():
    f, a, _ = case((0.55, 0.10, 0.35))
    decision, _ = choose(f, [a])
    assert decision["expected"]["gain"] == pytest.approx(-0.15)
    assert not decision["change"]


def test_price_error_and_ordinary_lock_survive_a_positive_upside():
    f, a, b = case()
    f["strategyError"] = {"paceMs": 1100, "paceTail": 1800}
    blocked, _ = choose(f, [a])
    assert blocked["expected"]["gain"] > 0 > blocked["expected"]["gainAfterError"]
    assert not blocked["change"]
    ok, winner = choose(f, [a, b])
    assert ok["change"] and winner == b
    f["strategyError"] = {}
    unpriced, _ = choose(f, [a])
    assert unpriced["expected"]["gainAfterError"] is None and not unpriced["change"]
    f, _, _ = case()
    plan = active(((13, "M"),))
    apply_strategy(f, plan)
    assert f["pitLocked"] and "autoUpdate" not in f


def test_recovery_tie_and_accepted_plan_use_the_same_order():
    f, a, b = case()
    a["stops"].append({"lap": 23, "tyre": "S"})
    assert recovery_choice([a, b]) == a
    assert recovery_choice([a, dict(b, expectation=a["expectation"])])["id"] == "B"
    plan = active(((15, "H"),))
    plan.evidence.update(observed(f))
    plan.evidence["position"] = 1
    apply_strategy(f, plan)
    assert f["autoUpdate"] == "A"
    assert f["decisionMetrics"]["expectation"]["rank"] == pytest.approx(2.35)
    assert f["decisionComparison"]["expected"]["gain"] == pytest.approx(0.65)
    assert f["updateReason"] == "position_gain"


@pytest.mark.parametrize("life", [28, 3, 1])
def test_neutral_extension_has_a_comparable_clock_and_no_invented_margin(life):
    f, now, wait = safety_car_window("VSC")
    f.update(fittedLife=life, wearObserved=True, measuredWearLife=5)
    fc = f["forecast"]
    fc.update(
        _rankCases=([1.0], [[91_000]]),
        _holdTimes=[95_000],
        rankModel={"draws": 1},
        acceptedExpectation={"rank": 2.0},
        canStretchFittedSet=True,
    )
    now.update(_finishTimes=[90_000], expectation={"rank": 1, "timeMs": 90_000})
    wait.update(_finishTimes=[94_000], expectation={"rank": 2, "timeMs": 94_000})
    apply_strategy(f, active(((13, "H"),)))
    assert f["updateReason"] == "neutral_pit"
    c = f["decisionComparison"]
    assert c["expected"]["continuedNeutralGain"] == 1
    assert c["thresholdMs"] is None and c["expected"]["gainAfterError"] is None


def test_measured_reserve_retains_the_error_test_but_never_hides_necessary_service():
    def choose_with(life, measured, legal=True):
        f, _, _ = case()
        f.update(
            fittedLife=life,
            wearObserved=True,
            measuredWearLife=measured,
            strategyError={},
        )
        f["forecast"].update(canStretchFittedSet=legal)
        apply_strategy(f, active(((15, "H"),)))
        return f

    for life in (1, 3, 5):
        hold = choose_with(life, 6)
        assert "autoUpdate" not in hold and hold["holdReason"] == "insufficient_data"
    assert choose_with(3, 5)["updateReason"] == "tyre_life"
    assert choose_with(3, 7, legal=False)["updateReason"] == "tyre_life"
    assert choose_with(0, 0)["updateReason"] == "tyre_life"


@pytest.mark.parametrize("probs", [[], [float("nan")], [-0.1, 1.1], [0.5], [1, 1]])
def test_invalid_probability_mass_is_not_silently_normalised(probs):
    with pytest.raises(ValueError, match="paired"):
        f125_core.score_rank_options((probs, [[1]] * len(probs)), [1] * len(probs), [])


def test_unpaired_fields_and_unsorted_time_boundaries_are_refused():
    for limits, times in (([[3, 1]], [1]), ([[100]], []), ([], [])):
        with pytest.raises(ValueError, match="paired"):
            f125_core.score_rank_options(([1], limits), [1], [(times, 10)])


def test_rare_gains_inside_sampling_noise_do_not_displace_a_committed_plan():
    n = 256

    def paired(k, branches):
        return f125_core.score_rank_options(
            ([1 / (n * branches)] * n * branches, [[100]] * n * branches),
            [110] * n * branches,
            [(([80] * k + [110] * (n - k)) * branches, 5)],
            n,
        )[0]

    single = paired(1, 1)
    assert single["gainAfterError"] == pytest.approx(1 / n)
    assert not clears_error(single)
    for branches in (1, 2):
        sparse = paired(2, branches)
        assert sparse["gainAfterError"] > sparse["samplingResolution"]
        assert not clears_error(sparse)
        assert not clears_error(
            dict(sparse, gainAfterError=None), neutral_without_margin=True
        )
        # The same mean, measured more precisely, is a legitimate edge.
        smaller_error = dict(
            sparse, samplingResolution=sparse["samplingResolution"] / 2
        )
        assert clears_error(smaller_error)
        unknown = dict(smaller_error, gainAfterError=None)
        assert not clears_error(unknown)
        assert clears_error(unknown, neutral_without_margin=True)
    assert clears_error(paired(60, 1))
    # The wet/dry paths have the same draws. They cannot artificially
    # double the effective sample count.
    assert paired(60, 1) == pytest.approx(paired(60, 2))


def test_forced_schedule_repair_does_not_grant_an_unpriced_extra_service():
    f, a, _ = case()
    a["stops"].append({"lap": 23, "tyre": "S"})
    f["strategyError"] = {"paceMs": 100, "paceTail": 300}
    plan = active(((9, "H"),))
    apply_strategy(f, plan)
    assert f["updateReason"] == "missed_stop"
    assert f["autoUpdate"] == "B"
    assert not f["decisionComparison"]["change"]


def test_integrity_rejects_probability_and_winner_forgery():
    from strategy_integrity import supported_attack, valid_expectation

    f, a, _ = case()
    decision, _ = choose(f, [a])
    assert supported_attack(decision)
    ev = decision["expected"]
    for key in (
        "holdRank",
        "gainProbability",
        "placesLost",
        "gain",
        "gainAfterError",
        "samplingResolution",
        "samplingGuard",
    ):
        assert not valid_expectation(dict(decision, expected=dict(ev, **{key: 50})))
    assert not supported_attack(dict(decision, bestEligibleGain=1.2))
    assert not supported_attack(dict(decision, thresholdMs=None))


def expanded(*, front=None, delays=None, **kwargs):
    original = f125_core.race_forecast

    def run(*args, **kw):
        return original(
            *args,
            **kw,
            explore=True,
            directions=True,
            rain_front=front,
            delay_inputs=delays,
        )

    with patch("f125_core.race_forecast", run):
        return simulate(**kwargs)


def test_weather_is_one_shared_front_and_observed_conditions_stay_intact():
    raw = {
        "weather": 2,
        "totalLaps": 24,
        "weatherOutlook": [(0, 2, 0), (5, 3, 65), (10, 3, 70)],
    }
    front = rain_window(raw, 8, 0, 90_000, {10: 1, 12: 1, 15: 1})
    assert front == (10, 14, 1, 65)

    def run(p):
        return expanded(front=(*front[:3], p), wet=True)

    wet, dry, mixed = run(100), run(0), run(65)
    weights, bounds = mixed["_rankCases"]
    assert sum(weights) == pytest.approx(1)
    assert len(weights) == len(bounds) == 2 * len(wet["_holdTimes"])
    for name in ("rank", "timeMs"):
        reference = (
            0.65 * wet["acceptedExpectation"][name]
            + 0.35 * dry["acceptedExpectation"][name]
        )
        assert mixed["acceptedExpectation"][name] == pytest.approx(
            reference, abs=1 if name == "timeMs" else 1e-9
        )
    assert mixed["acceptedMs"] == wet["acceptedMs"] == dry["acceptedMs"]
    with pytest.raises(ValueError, match="rain front"):
        expanded(front=(8, 11, 1, 10))


def test_stratified_timing_and_service_risk_are_paired_and_reproducible():
    fc = expanded(delays=(0, [(0, 0)] * 3 + [(0, 2000)]))
    assert fc["acceptedExpectation"]["delayMs"] == 500
    assert fc["rankModel"]["rivalDistributions"] == 1
    assert expanded(private=True)["rankModel"]["rivalDistributions"] == 0
    assert (
        fc["_holdTimes"]
        == expanded(delays=(0, [(0, 0)] * 3 + [(0, 2000)]))["_holdTimes"]
    )
    same = next(r for r in fc["searchOptions"] if r["stops"] == [(12, "H")])
    assert same["expectation"] == fc["acceptedExpectation"]
    assert same["_finishTimes"] == fc["_holdTimes"]
    for r in fc["searchOptions"]:
        assert 1 <= r["expectation"]["rank"] <= 2
        assert len(r["_finishTimes"]) == fc["rankModel"]["draws"]
    json.dumps(fc, allow_nan=False)


def test_large_batched_search_matches_separate_weather_runs_on_every_schedule():
    # The mixed request crosses the batching threshold. The single-weather
    # calls price the same field sequentially, including all later services.
    def run(p):
        return expanded(
            front=(18, 24, 1, p),
            stock=[("H", 200, 17), ("M", 0, 10), ("S", -300, 1)],
            delays=(0, [(0, 0)] * 3 + [(25, 2000)]),
        )["searchOptions"]

    wet, dry, mixed = run(100), run(0), run(36)
    assert 128 <= len(mixed) < 256
    assert {len(row["stops"]) for row in mixed} == {1, 2, 3}
    assert any(row["expectation"]["trafficMs"] for row in mixed)
    for w, d, m in zip(wet, dry, mixed, strict=True):
        assert w["stops"] == d["stops"] == m["stops"]
        assert m["_finishTimes"] == w["_finishTimes"] + d["_finishTimes"]
        assert m["expectation"]["rank"] == pytest.approx(
            0.36 * w["expectation"]["rank"] + 0.64 * d["expectation"]["rank"]
        )


@pytest.mark.parametrize("private", [False, True])
def test_rival_choices_follow_the_weather_branch_with_the_same_driver_draws(private):
    dry = expanded(private=private)
    rain = expanded(private=private, wet=True)
    missed = expanded(private=private, wet=True, front=(10, 24, 1, 0))
    surprise = expanded(private=private, front=(10, 24, 1, 100))
    mixed = expanded(private=private, wet=True, front=(10, 24, 1, 30))
    assert dry["_rankCases"][1] != rain["_rankCases"][1]
    assert missed["_rankCases"] == dry["_rankCases"]
    assert surprise["_rankCases"] == rain["_rankCases"]
    assert mixed["_rankCases"][1] == rain["_rankCases"][1] + dry["_rankCases"][1]
    assert mixed["_holdTimes"] == rain["_holdTimes"] + dry["_holdTimes"]
    # Conditional outcomes only price the decision. Keep the live, published
    # forecast unchanged and don't invent private measurements.
    assert mixed["rivals"] == rain["rivals"]
    assert mixed["rankModel"]["rivalDistributions"] == int(not private)


def pace_sample(last=90_400):
    sets = [("H", 200, 20), ("S", -300, 18)]
    laps = [(n, 90_000 + n * 100) for n in range(4)] + [(4, last)]
    return f125_core.race_forecast(
        [("ME", 0, "M", 5, last + 100, laps)],
        0,
        (6, 19),
        (0, False, False),
        20_000,
        [],
        ([], sets, [], None),
        ([("ME", sets, 0, False, False, None, [("M", 100, 5)])], None),
        explore=True,
        directions=True,
        lap_fraction=0.0,
        accepted_stops=[(12, "H")],
    )


def test_pace_is_paired_on_common_laps_only_without_double_counting_noise():
    fc = pace_sample()

    def spread(lap, tyre):
        row = next(r for r in fc["searchOptions"] if r["stops"] == [(lap, tyre)])
        return pstdev(a - b for a, b in zip(row["_finishTimes"], fc["_holdTimes"]))

    assert spread(12, "H") == 0
    # One mismatched lap has less residual variation than seven.
    assert 0 < spread(11, "H") < spread(12, "S")
    assert fc["rankModel"]["measuredPaces"] == 1


def test_one_abnormally_slow_last_lap_after_rising_times_does_not_repeat():
    normal = pace_sample()
    incident = pace_sample(102_400)
    assert normal["rankModel"]["paceMadMs"] == incident["rankModel"]["paceMadMs"]
    assert (
        abs(
            incident["acceptedExpectation"]["timeMs"]
            - normal["acceptedExpectation"]["timeMs"]
        )
        < 500
    )


def test_replacement_cannot_bank_a_fast_opening_lap_every_lap_until_finish():
    def price(pace):
        sets = [("S", -1_200, 13)]
        inputs = [("D", sets, 0, False, False, None, [("H", 700, 3)])]
        fc = f125_core.race_forecast(
            [("D", 0, "H", 7, 68_600, pace)],
            0,
            (18, 29),
            (0, False, False),
            16_000,
            [],
            ([], sets, [("D", 17)], None),
            (inputs, None),
            accepted_stops=[],
            directions=True,
            serviced=True,
            explore=True,
        )
        soft = next(r for r in fc["searchOptions"] if r["stops"] == [(21, "S")])
        return fc["acceptedExpectation"]["timeMs"] - soft["expectation"]["timeMs"]

    # Both series have the same noisy adjacent-difference input. The first
    # stabilises. The second shows a sustained decline across every clean lap.
    ages = (1, 2, 3, 5, 6)
    assert price(list(zip(ages, (67_000, 68_100, 68_800, 68_700, 68_300)))) < 0
    assert price([(n, 65_800 + 400 * n) for n in ages]) > 0
