import pytest
from fuel_scores import score

from fuel_strategy import fuel_estimate
from practice_sim import strategy_profiles, summarize


def lap(n, **extra):
    return dict(
        {
            "lap": n,
            "completed": True,
            "lineStart": True,
            "used": False,
            "start": {"compound": 17, "weather": 0, "age": n, "set": 1, "fuel": 18 - n},
            "ms": 90000 + n * 100,
            "fuelKg": 1.5,
            "deltaWear": [1, 2, 3, 4],
            "reasons": ["incomplete measurements"],
        },
        **extra,
    )


def test_missing_channels_do_not_erase_complete_measurements_or_include_partial_laps():
    rows = [
        lap(1, fuelKg=None),
        lap(2, deltaWear=None),
        lap(3, ms=None),
        lap(4, completed=False),
        lap(5, reasons=["flag"]),
        lap(6, reasons=["telemetry gap"]),
        lap(7, invalidSeen=True),
        lap(8, reasons=["traffic"]),
        lap(9, pitSeen=True),
    ]
    result = summarize(rows)
    assert result["lapsUsed"] == 1
    assert result["fuelLaps"] == result["wearLaps"] == result["paceLaps"] == 3
    profile = strategy_profiles([{"laps": rows}])[0]
    assert profile["kgPerLap"] == 1.5 and profile["fuelLaps"] == 3
    assert profile["tyres"]["M"]["wheelRates"] == [1, 2, 3, 4]
    assert profile["tyres"]["M"]["pairs"] == 1
    assert profile["tyres"]["M"]["fuelEffectMsKg"] is None
    assert profile["playerLaps"] == 4
    assert profile["excludedLaps"] == 4


def test_one_channel_profiles_cannot_invent_other_rates():
    from race_life import rates_for

    result = strategy_profiles([{"laps": [lap(1, deltaWear=None, ms=None)]}])[0]
    assert result["fuelLaps"] == 1
    assert result["tyres"]["M"]["wearPct"] is None
    assert rates_for(0, result["tyres"], None)["M"][1] is None
    timing = strategy_profiles(
        [{"laps": [lap(1, deltaWear=None, fuelKg=None, historyConfirmed=True)]}]
    )[0]
    assert timing["fuelLaps"] == 0 and timing["kgPerLap"] is None
    assert timing["tyres"]["M"]["paceMs"] == 90100


def test_race_observations_are_scoped_to_surface_and_reserve_is_not_subtracted():
    profiles = {0: {"kgPerLap": 1.6, "fuelLaps": 3, "fuelSd": 0.02}}
    car = {"completedFuel": [(3, 0, 1.4)], "fuelKg": 9.0, "fuelCapacityKg": 10}
    first = fuel_estimate(profiles, [0] * 10, 3.5, car)
    assert first["fuelSource"] == "Race sim" and first["fuelBalanceKg"] == -1.4
    assert first["overCapacity"]
    car["completedFuel"].append((2, 0, 1.4))
    revised = fuel_estimate(profiles, [0] * 10, 3.5, car)
    assert revised["fuelSource"] == "Race laps" and revised["fuelBalanceKg"] == -0.1
    assert revised["burnKg"] == 9.1 and revised["saveKgLap"] == 0.015
    assert revised["fuel"]["kg"] == 10.5
    assert fuel_estimate(profiles, [0] * 9 + [1], 3.5, car)["fuel"] is None
    car["completedFuel"] += [(5, 1, 1.1), (6, 1, 1.1)]
    mixed = fuel_estimate(profiles, [0] * 9 + [1], 6.5, car)
    assert mixed["burnKg"] == 4.6
    car["fuelStatusFresh"] = False
    stale = fuel_estimate(profiles, [0] * 10, 6.5, car)
    assert stale["fuelBalanceKg"] is None and stale["saveKgLap"] is None


def test_blend_outlier_and_no_data():
    car = {"completedFuel": [(n, 0, 1.5 if n < 6 else 2.8) for n in range(2, 7)]}
    res = fuel_estimate({0: {"kgPerLap": 1.55, "fuelLaps": 5}}, [0] * 16, 6, car)
    assert res["fuelSource"] == "Race + sim" and res["burnKg"] == pytest.approx(15.143)
    assert fuel_estimate({}, [], 0, {})["fuel"] is None
    assert fuel_estimate({}, [0], 1, car)["fuel"] is None
    assert (
        fuel_estimate({}, [0], 0, {"fuelKg": 15, "fuelMarginLaps": 0})["fuel"] is None
    )


def test_red_flag_can_use_a_separate_spare_of_the_removed_compound(monkeypatch):
    from test_weekend_engine import grid

    import race_life

    raw = grid()
    car = raw["cars"][0]
    mounted = (17, 60, False, 1, 0, True)
    spare = (17, 5, True, 6, 0, False)
    hard = (18, 0, True, 5, 0, False)
    car.update(lap=11, stints=[(255, 17)], tyreSets=[mounted, spare, hard])
    seen = []

    def project(context, frame, profiles, pit_ms):
        if context.get("gridStart") == "H":
            seen.extend(context["cars"][0]["tyreSets"])
            return {
                "durationMs": 970000,
                "segments": [
                    {"start": 0, "end": 5, "tyre": "H", "points": []},
                    {"start": 5, "end": 10, "tyre": "M", "points": []},
                ],
            }
        return None

    monkeypatch.setattr(race_life, "project", project)
    result = race_life.restart_chart(raw, {}, {}, 20000)
    assert seen == [spare, hard]
    assert result["projectionBasis"]["distance"] == "Restart"
    assert result["segments"][1]["start"] == 15 and result["total"] == 20
    assert car["tyreSets"] == [mounted, spare, hard]


def test_only_crossings_earlier_than_every_later_rewind_are_retained():
    from fuel_scores import retained_laps

    row = {
        "finalEpoch": 4,
        "rewindLimits": [(0, 600), (500, 380)],
        "lapStats": [
            {"lap": 1, "epoch": 1, "tick": 1},
            {"lap": 2, "epoch": 2, "tick": 200},
            {"lap": 3, "epoch": 2, "tick": 450},
            {"lap": 3, "epoch": 3, "tick": 390},
            {"lap": 3, "epoch": 4, "tick": 500},
            {"lap": 4, "epoch": 4, "tick": 530},
        ],
    }
    assert [(x["lap"], x["epoch"]) for x in retained_laps(row)] == [
        (2, 2),
        (3, 4),
        (4, 4),
    ]


def test_fuel_scores_exclude_abandoned_branches_missing_finishes_and_shortened_races():
    p = {
        "fuelRemainingLaps": 5,
        "fuelBalanceKg": 1.5,
        "fuelSource": "Race laps",
        "burnKg": 7.5,
    }
    r = {
        "lap": 6,
        "fuel": p,
        "epoch": 2,
        "tank": 9.0,
        "fpRate": 1.6,
        "fuelMarginLaps": 1,
    }
    raw = {
        "id": "1",
        "uid": "2",
        "finishFuelKg": 1.2,
        "official": {"status": 3, "laps": 10},
        "totalLaps": 10,
        "finalEpoch": 2,
        "lapStats": [r, dict(r, epoch=1)],
    }
    stats = score([raw, dict(raw, totalLaps=11), dict(raw, finishFuelKg=None)])[
        "groups"
    ]["all"]
    assert stats["errors"]["n"] == 1 and stats["errors"]["maeKg"] == 0.3
    assert stats["fp"]["reference"]["maeKg"] == 0.2
    raw["lapStats"][1].update(flag="SC", lap=7)
    assert score([raw])["groups"]["neutral_seen"]["errors"]["n"] == 0
    raw["lapStats"][1].update(epoch=2, fuel=None)
    assert score([raw])["groups"]["neutral_seen"]["errors"]["n"] == 1
