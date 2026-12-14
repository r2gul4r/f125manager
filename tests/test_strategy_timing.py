"""Hand-priced laps and timing-line checks, independent of the Rust integrator."""

import pytest

import f125_core
from live_timing import pit_laps, running_pace, weather_laps


def price(
    stops,
    *,
    fraction=0.25,
    rival_gap=None,
    penalty=0,
    losses=None,
    delta=-1000,
    duels=None,
):
    stock = [("H", delta, 20)]
    entries = [("ME", 0, "M", 2, 80000, [])]
    cars = [("ME", stock, penalty, bool(penalty), False, None, [])]
    if rival_gap is not None:
        entries.append(("RIV", rival_gap, "M", 2, 80000, []))
        cars.append(("RIV", [], 0, False, False, None, []))
    return f125_core.race_forecast(
        entries,
        0,
        (8, 10),
        (0, False, bool(losses)),
        20000,
        [],
        ([], stock, [(c[0], 20) for c in entries], None),
        (cars, None),
        serviced=True,
        accepted_stops=stops,
        lap_fraction=fraction,
        quick_losses=losses,
        proposal=next(iter(stops), None),
        audit_horizons=[1, 2, 3],
        pass_outcomes=duels,
    )


@pytest.mark.parametrize(
    ("stops", "expected"),
    [
        ([], 20000 + 80090 + 80180),
        ([(8, "H")], 20000 + 20000 + 79000 + 79055),
        ([(9, "H")], 20000 + 80090 + 20000 + 79000),
    ],
)
def test_only_the_unfinished_inlap_is_driven_on_the_fitted_set(stops, expected):
    short = price(stops)
    assert short["acceptedMs"] == expected
    assert price(stops, fraction=1)["acceptedMs"] == expected + 60000
    assert price(stops, fraction=0)["acceptedMs"] == expected - 20000
    for p in short["plans"]:
        assert p["attackMs"] == p["remainingMs"] == sum(p["timeCostsMs"].values())
        if p["stops"] == stops:
            assert p["attackMs"] == short["acceptedMs"]


def test_current_and_future_pits_use_their_own_service_loss_and_charge_penalty_once():
    losses = [[(11000, 3), (16000, 2)], [(19000, 5), (24000, 4)]]
    now = price([(8, "H")], penalty=5, losses=losses)
    later = price([(9, "H")], penalty=5, losses=losses)
    assert now["tyreExits"][0]["lossMs"] == 16000
    assert later["tyreExits"][1]["lossMs"] == 24000
    assert now["acceptedMs"] == 20000 + 11000 + 79000 + 79055 + 5000
    assert later["acceptedMs"] == 20000 + 80090 + 19000 + 79000 + 5000


def test_traffic_cost_begins_after_rejoin_and_requires_catching_the_car():
    blocked = price([(8, "H")], rival_gap=19800, delta=-2000)
    # A 3 s gap survives the 2.09 s out-lap gain but not the following
    # 2.125 s. A 5 s gap is still open at the flag.
    delayed = price([(8, "H")], rival_gap=17000, delta=-2000)
    clear = price([(8, "H")], rival_gap=15000, delta=-2000)
    assert delayed["auditHorizons"]["Codex"][2][0][1] == -20000 + 2090
    assert delayed["auditHorizons"]["Codex"][3][0][1] == -20000 + 2090 + 2125 - 1000
    assert delayed["acceptedMs"] == clear["acceptedMs"] + 1000
    assert blocked["tyreExits"][0]["aheadGapMs"] == 200
    assert blocked["acceptedMs"] == clear["acceptedMs"] + 1000
    row = next(p for p in blocked["plans"] if p["id"] == "Codex")
    assert row["timeCostsMs"]["traffic"] == 1000
    assert blocked["auditHorizons"]["Codex"][1][0][1] == -20000
    assert blocked["auditHorizons"]["Codex"][2][0][1] == -20000 + 2090 - 1000


def test_two_laps_in_traffic_do_not_count_a_pass():
    stuck = price([(8, "H")], rival_gap=19800, delta=-300)
    row = next(p for p in stuck["plans"] if p["id"] == "Codex")
    # 390 + 425 ms closing vs 200 ms lead. Stay 1 ms behind the car.
    assert row["rejoinTraffic"] == {
        "positions": [2],
        "delayedLaps": 2,
        "nearby": 1,
        "passes": 0,
        "delayMs": 616,
    }


def test_track_battles_affect_subsequent_attempts_without_changing_rejoin():
    def delay(duels):
        frame = price([(8, "H")], rival_gap=19800, delta=-300, duels=duels)
        return next(p for p in frame["plans"] if p["id"] == "Codex")["rejoinTraffic"]

    hard, easy = delay((0, 12)), delay((12, 0))
    assert hard["positions"] == easy["positions"] == [2]
    assert (
        hard["delayMs"] > easy["delayMs"]
        and easy["passes"] == 1
        and hard["passes"] == 0
    )


def test_observed_service_across_the_line_excludes_both_contaminated_laps():
    car = {
        "slot": 1,
        "lap": 16,
        "pit": False,
        "lastMs": 101000,
        "currentMs": 0,
        "history": [(72000, [], 1)] * 13 + [(76426, [], 1), (101000, [], 1)],
        "stints": [(13, 17), (255, 16)],
    }
    blocked = pit_laps({"player": 0}, car)
    assert blocked == {14, 15}
    assert running_pace(car, 4294, blocked) == (72000, False)
    assert running_pace(
        dict(
            car,
            slowLaps=[13],
            history=car["history"][:12] + [(135000, [], 1)] + car["history"][13:],
        ),
        4294,
        blocked,
    ) == (72000, False)


def test_weather_clock_converts_minutes_to_first_affected_lap_start():
    samples = [(2, 3, 85), (3, 0, 0), (4, 4, 10)]
    assert weather_laps(samples, 7, 30000, 75000, 20) == {9: 1, 10: 0}
    assert weather_laps(samples, 7, 30001, 75000, 20) == {10: 0}


def test_invalid_time_fraction_cannot_create_a_forecast():
    with pytest.raises(ValueError):
        price([], fraction=float("nan"))


def test_standing_start_cannot_be_extrapolated_into_a_full_race_pace():
    car = {"lap": 1, "lastMs": 0, "currentMs": 6933, "distance": 263, "pit": False}
    assert running_pace(car, 4294) == (0, False)


def test_front_wing_repair_counts_only_the_laps_after_the_planned_stop():
    from live_timing import race_operations

    car = {
        "position": 2,
        "lap": 7,
        "slot": 0,
        "history": [(t, [], 1) for t in [80000] * 5 + [82000]],
    }
    raw = {
        "player": 0,
        "weather": 0,
        "totalLaps": 12,
        "damagePercent": {"frontLeft": 8},
        "serviceForecast": [(2, 20000, 3), (3, 24000, 2)],
    }
    frame = {
        "availableTyres": ["H"],
        "flag": "TRACK CLEAR",
        "mode": "race",
        "pitLossMs": 20000,
    }
    assert "wing_service" in race_operations(
        raw, [car], car, frame, [{"lap": 9, "tyre": "H"}]
    )
    for stops in ([], [{"lap": 10, "tyre": "H"}], [{"lap": 11, "tyre": "H"}]):
        assert "wing_service" not in race_operations(raw, [car], car, frame, stops)


@pytest.mark.parametrize(
    ("changed", "past_line", "expected"),
    [
        (True, True, [6000, 6000]),
        (False, True, [5000, 965]),
        (False, False, [6000, 1910]),
    ],
)
def test_rival_mid_service_pays_only_the_unpaid_loss_and_uses_the_observed_set(
    changed, past_line, expected
):
    field = [("ME", 0, "M", 2, 80000, []), ("RIV", 10000, "M", 0, 80000, [])]
    obs = [("RIV", [("H", -4000, 20)], 0, False, True, 14000, [])]
    result = f125_core.race_forecast(
        field,
        0,
        (8, 10),
        (0, False, False),
        20000,
        [],
        ([], [], [("ME", 20), ("RIV", 20)], None),
        (obs, None),
        serviced=True,
        quick_losses=[[(17000, 4), (25000, 4)], [(17000, 4), (25000, 4)]],
        ongoing_pits=[("RIV", changed, past_line)],
        audit_horizons=[1, 2],
        lap_fraction=0.25,
    )
    assert [result["auditHorizons"]["A"][h][0][2] for h in (1, 2)] == expected


def test_illegal_dry_no_stop_cannot_be_compared_as_the_accepted_finishing_rank():
    result = f125_core.race_forecast(
        [("ME", 0, "M", 2, 80000, [])],
        0,
        (8, 10),
        (0, False, False),
        20000,
        [],
        ([], [], [("ME", 20)], None),
        accepted_stops=[],
        mandatory_changes=["ME"],
    )
    assert result["acceptedRuleMet"] is False and result["acceptedAvailable"] is False


def test_crossover_exit_prices_simultaneous_rival_stops_separately_and_excludes_private_tyres():
    field = [
        (code, i * 3000, t, 2, 80000, [])
        for i, (code, t) in enumerate(
            [("ME", "M"), ("DRY", "M"), ("PRIVATE", "M"), ("WET", "I")]
        )
    ]

    def exit_at(surface):
        return f125_core.race_forecast(
            field,
            0,
            (3, 7),
            (surface, False, False),
            20000,
            [],
            ([], [], [], None),
            private_tyres=["PRIVATE"],
            lap_fraction=0,
        )["tyreExits"][0]

    assert (exit_at(1)["position"], exit_at(1)["crossoverPosition"]) == (4, 3)
    assert exit_at(0)["crossoverPosition"] == 3


def test_completed_finish_uses_the_last_lap_time_only_after_the_game_freezes_at_the_line():
    from calibrate_strategy import completed

    car = {
        "result": 3,
        "lap": 2,
        "currentMs": 16,
        "distance": 2,
        "lastMs": 71000,
        "history": [(72000, [18000, 36000, 18000], 15), (0, [17800, 36200, 0], 15)],
    }
    assert completed(car, 1, 2) == 143000
    for change in (
        {"result": 4},
        {"currentMs": 68000},
        {"distance": 3800},
        {"lastMs": 50000},
    ):
        assert completed(dict(car, **change), 1, 2) is None
