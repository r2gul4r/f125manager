"""Wire integration and policy regressions for strategy-only UDP observations."""

import socket
import struct
from time import monotonic, sleep

import pytest
from test_live_udp import packets

import f125_core
from strategy_observations import atypical_laps, battle_cost
from strategy_review import review


@pytest.mark.parametrize(
    "laps,neutral,expected",
    [
        ([(0, 80000), (1, 80000), (2, 80000)], False, 80500),
        ([(0, 80000), (1, 80000), (2, 80000)], True, 84000),
        ([(0, 80000), (2, 80000)], False, 84000),
        ([(0, 80000), (1, 81000), (2, 82000)], False, 84000),
    ],
)
def test_live_split_is_paid_once_and_sustained_fade_survives(laps, neutral, expected):
    result = f125_core.race_forecast(
        [("ME", 0, "M", 3, 84000, laps)],
        0,
        (8, 10),
        (0, False, neutral),
        20000,
        [],
        ([], [], [("ME", 20)], None),
        ([("ME", [], 0, False, False, None, [("M", 90, 3)])], None),
        serviced=True,
        accepted_stops=[],
        lap_fraction=0.25,
    )
    assert result["acceptedMs"] == 21000 + expected + 90 + expected + 180


@pytest.mark.parametrize("year", [2025, 2026])
def test_official_result_and_timing_are_independent(year):
    rx = f125_core.UdpReceiver("127.0.0.1", 0)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:

            def send(p):
                sock.sendto(p, ("127.0.0.1", rx.port))

            def wait_for(check):
                end = monotonic() + 3
                while monotonic() < end:
                    current = rx.snapshot()
                    if check(current):
                        return current
                    sleep(0.005)
                pytest.fail("timed out waiting for UDP evidence")

            wire = packets(year, frame=42)
            flash = bytearray(45)
            flash[:29] = packets(year, frame=40)[2][:29]
            flash[6] = 3
            flash[29:33] = b"FLBK"
            struct.pack_into("<I", flash, 33, 10)
            send(flash)
            for p in wire.values():
                send(p)
            result = bytearray(1134 if year == 2026 else 1042)
            result[:29] = wire[2][:29]
            result[6] = 8
            result[29] = 2
            at = 30 + 46
            result[at] = 1
            result[at + 1] = 52
            result[at + 5] = 3
            result[at + 19] = 5
            struct.pack_into("<II", result, 19, 0, 0)
            send(result)  # stale result before chequered flag
            send(result[:-1])
            raw = wait_for(lambda r: r["rejected"] == 1)
            assert "finalClassification" not in raw
            lap = packets(year, frame=43)[2]
            lap[29 + 57 + 45] = 3
            send(lap)
            send(result)
            raw = wait_for(lambda r: "finalClassification" in r)
            assert raw["timingBranch"] == 40
            assert raw["finalClassification"] == {
                "slot": 1,
                "position": 1,
                "status": 3,
                "penaltySeconds": 5,
                "laps": 52,
            }
            assert next(c for c in raw["cars"] if c["slot"] == 1)["position"] == 2
            assert review(raw, [])["finish"] == 1
            raw["finalClassification"]["status"] = 4
            assert review(raw, [])["finish"] is None
            for p in packets(year, uid=456, frame=1).values():
                send(p)
            send(result)
            fresh = wait_for(lambda r: r.get("uid") == "456" and r.get("cars"))
            assert "finalClassification" not in fresh
    finally:
        rx.close()


def test_only_matched_drivers_price_battles():
    hist = [(90000, [], 1), (90000, [], 1), (92000, [], 1)]
    field = [{"slot": i, "history": hist, "lap": 4} for i in range(6)]
    raw = {
        "cleanBattles": [(3, i, i + 1, i == 0) for i in (0, 2, 4)],
        "clearRaceLaps": [(i, 2) for i in (0, 2, 4)],
    }
    exclude = {i: set() for i in range(6)}
    cost, stats = battle_cost(raw, field, 4, 1000, exclude)
    assert (cost, stats["matchedDrivers"], stats["passes"], stats["held"]) == (
        1500,
        3,
        1,
        2,
    )
    assert battle_cost(dict(raw, safety=1), field, 4, 1000, exclude) == (1000, {})
    assert battle_cost(dict(raw, weather=3), field, 4, 1000, exclude) == (1000, {})
    exclude[5].add(3)
    assert battle_cost(raw, field, 4, 1000, exclude)[0] == 1000
    assert battle_cost(raw, field, 3, None, exclude)[0] is None


@pytest.mark.parametrize(
    "sample,ms,why",
    [
        ((90, 90, 50000, 0.12, 0), 93000, "slip"),
        ((70, 90, 50000, 0.03, 0), 93000, "coldTyres"),
        ((90, 90, 900000, 0.03, 0.6), 87000, "deployment"),
        ((90, 90, 900000, 0.03, 0), 87000, None),
        ((90, 90, 50000, 0.12, 0), 90050, None),
        ((None, None, None, None, None), 93000, None),
    ],
)
def test_sensor_needs_pace_confirmation_and_isolated_change(sample, ms, why):
    normal = (90, 90, 50000, 0.03, 0)
    raw = {"driverLapSensors": [(n, *normal) for n in range(2, 7)] + [(7, *sample)]}
    car = {"lap": 8, "history": [(90000, [], 1)] * 6 + [(ms, [], 1)], "wear": [25] * 4}
    assert atypical_laps(raw, car, set()) == ({7: why} if why else {})
    assert atypical_laps(raw, car, {7}) == {}
    assert atypical_laps(raw, dict(car, stints=[(5, 18)]), set()) == {}
    assert car["wear"] == [25] * 4
    assert car["history"][-1][0] == ms
    raw["driverLapSensors"].append((8, *sample))
    car["history"].append((ms, [], 1))
    car["lap"] = 9
    assert atypical_laps(raw, car, set()) == {}
