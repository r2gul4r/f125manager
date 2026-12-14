import asyncio
from time import time_ns

import pytest
from test_practice_programmes import raw

from practice_sim import RaceSim, meeting, strategy_profiles, usable_lap
from race_strategy import AdvisorView, RacePlanStore


def snapshot(n, lap, current, *, pit=False, status=1, fuel=8.0, wear=10.0, **extra):
    base = raw(
        epoch=1,
        timingFrame=n,
        fpClock=float(n),
        ageMs=0,
        length=4000,
        fpTelemetryFresh=True,
        fpStatusFresh=True,
        fpDamageFresh=True,
        trackTemp=40,
        airTemp=26,
        weather=0,
    )
    base["cars"][0].update(
        lap=lap,
        currentMs=current,
        pit=pit,
        driverStatus=status,
        fuelKg=fuel,
        wheelWear=[wear + i * 0.1 for i in range(4)],
        surfaceTemps=[82, 83, 88, 89],
        age=lap,
        fittedSetIndex=4,
        speed=0 if pit else 180,
        distance=25,
        result=2,
        lastMs=90000,
        splits=[30000, 31000],
        invalid=False,
    )
    return {**base, **extra}


def test_only_armed_run_reaches_weekend_race(tmp_path):
    store = RacePlanStore(tmp_path)
    sim = RaceSim(store.programmes)
    garage = snapshot(1, 1, 0, pit=True, status=0)
    session = "42/1"
    sim.observe(garage)

    def drive():
        for n, lap, ms, fuel, wear, status in [
            (2, 1, 46000, 8.3, 9.0, 3),
            (3, 2, 100, 8.0, 10.0, 1),
            (4, 2, 89950, 6.6, 13.0, 1),
            (5, 3, 100, 6.5, 13.1, 1),
            (6, 3, 89950, 5.2, 16.0, 1),
            (7, 4, 100, 5.1, 16.2, 2),
        ]:
            sim.observe(snapshot(n, lap, ms, fuel=fuel, wear=wear, status=status))
        sim.observe(snapshot(8, 4, 6000, pit=True, status=0))

    drive()
    assert not store.programmes.manual_results(meeting(garage), 2**62)
    sim.arm(garage, session)
    sim.arm(garage, session)
    drive()
    loaded = RaceSim(store.programmes).view(garage)
    assert (
        loaded["phase"] == "complete"
        and loaded["lapsUsed"] == 2
        and loaded["total"] == 2
    )
    (result,) = store.programmes.manual_results(meeting(garage), 2**62)
    assert result["kgPerLap"] == pytest.approx(1.45) and result[
        "fuelSd"
    ] == pytest.approx(0.05)
    sample = result["laps"][1]
    assert sample["sectors"] == [30000, 31000, 29000] and sample["start"]["temps"] == [
        82,
        83,
        88,
        89,
    ]
    assert sample["start"]["set"] == 4 and sample["deltaWear"] == pytest.approx(
        [3.1] * 4
    )
    race = {**garage, "uid": "101", "sessionType": 15}
    view = AdvisorView(store, directions=True)
    asyncio.run(view.prepare(race, tmp_path, time_ns() // 1_000_000))
    assert view.profiles[0]["tyres"]["M"]["paceMs"] == 90000
    assert view.profiles[0]["tyres"]["M"]["wheelRates"] == pytest.approx([3.1] * 4)
    assert 1 not in view.profiles
    asyncio.run(
        view.prepare(dict(race, weekendLink=9), tmp_path, time_ns() // 1_000_000)
    )
    assert view.profiles == {}
    with pytest.raises(ValueError):
        sim.arm(race, "101/1")
    drive()
    assert len(store.programmes.manual_results(meeting(garage), 2**62)) == 1


@pytest.mark.parametrize("first_ms,clock_step,valid_start", [(33, 1, True), (3100, 1, False), (33, 4, False)])
@pytest.mark.parametrize("approach_distance", [-5, 3970])
def test_flying_start_keeps_first_timed_lap_and_excludes_garage_return(tmp_path, first_ms, clock_step, valid_start, approach_distance):
    sim = RaceSim(RacePlanStore(tmp_path).programmes)
    garage = snapshot(1, 1, 0, pit=True, status=0)
    sim.arm(garage, "42/1")
    approach = snapshot(2, 1, 0, status=3)
    approach["cars"][0]["distance"] = approach_distance
    sim.observe(approach)
    n = 2 + clock_step
    sim.observe(snapshot(n, 1, first_ms, fuel=11.3, wear=7))
    sim.observe(snapshot(n+1, 2, 75, fuel=10, wear=12))
    sim.observe(snapshot(n+2, 2, 1800, pit=True, status=0))
    view = sim.view(garage)
    assert view["phase"] == "complete"
    assert view["total"] == 1 and view["lapsUsed"] == int(valid_start)
    assert [p["lap"] for p in view["points"]] == [1]
    if valid_start:
        assert view["kgPerLap"] == pytest.approx(1.3)
        assert view["wearPct"] == pytest.approx(5)


@pytest.mark.parametrize("length", [1, 3, 8, 17])
def test_count_each_finish_with_missing_fuel_or_lap_time(tmp_path, length):
    sim = RaceSim(RacePlanStore(tmp_path).programmes)
    garage = snapshot(1, 1, 0, pit=True, status=0)
    sim.arm(garage, "42/1")
    sim.observe(snapshot(2, 1, 0, status=3))
    for n in range(1, length + 2):
        raw = snapshot(n + 2, n, 80, fpStatusFresh=False)
        raw["cars"][0]["lastMs"] = 0
        sim.observe(raw)
    sim.observe(snapshot(length + 4, length + 1, 3100, pit=True, status=0))
    view = sim.view(garage)
    assert view["total"] == length and view["lapsUsed"] == 0
    assert [p["lap"] for p in view["points"]] == list(range(1, length + 1))


@pytest.mark.parametrize("delayed", [False, True])
def test_numbered_history_recovers_laps_across_packet_gap(tmp_path, delayed):
    sim = RaceSim(RacePlanStore(tmp_path).programmes)
    garage = snapshot(1, 1, 0, pit=True, status=0)
    sim.arm(garage, "42/1")
    sim.observe(snapshot(2, 1, 2500))
    after = snapshot(3, 4, 5000)
    history = [(90000+i, [30000]*3, 15) for i in range(3)]
    after["cars"][0]["history"] = [] if delayed else history
    sim.observe(after)
    garage = snapshot(4, 4, 6500, pit=True, status=0)
    garage["cars"][0]["history"] = history
    sim.observe(garage)
    view = sim.view(garage)
    assert [p["ms"] for p in view["points"]] == [90000, 90001, 90002]
    assert not view["lapsUsed"] and view["total"] == 3


def test_number_advancing_in_pit_without_finish_is_partial(tmp_path):
    sim = RaceSim(RacePlanStore(tmp_path).programmes)
    garage = snapshot(1, 1, 0, pit=True, status=0)
    sim.arm(garage, "42/1")
    sim.observe(snapshot(2, 1, 500))
    sim.observe(snapshot(3, 2, 80))
    sim.observe(snapshot(4, 2, 47000, status=2))
    sim.observe(snapshot(5, 3, 0, pit=True, status=0))
    assert [p["lap"] for p in sim.view(garage)["points"]] == [1]


@pytest.mark.parametrize("new_finish,split3,expected", [(True, 30000, 1), (True, 0, 0), (False, 30000, 0)])
def test_instant_garage_return_matches_only_new_complete_history(tmp_path, new_finish, split3, expected):
    sim = RaceSim(RacePlanStore(tmp_path).programmes)
    garage = snapshot(1, 1, 0, pit=True, status=0)
    sim.arm(garage, "42/1")
    flying = snapshot(2, 1, 2300)
    history = [(90000, [30000, 30000, split3], 15)]
    flying["cars"][0]["history"] = [] if new_finish else history
    sim.observe(flying)
    returned = snapshot(3, 1, 0, pit=True, status=0)
    returned["cars"][0]["history"] = history
    sim.observe(returned)
    assert sim.last["total"] == expected and sim.last["lapsUsed"] == 0


def test_flashback_incomplete_or_stale_laps_never_feed_strategy(tmp_path):
    store = RacePlanStore(tmp_path).programmes
    sim = RaceSim(store)
    garage = snapshot(1, 1, 0, pit=True, status=0)
    sim.arm(garage, "42/1")
    sim.observe(snapshot(2, 1, 3100, status=3))
    sim.observe(snapshot(3, 2, 80))
    sim.observe(snapshot(4, 2, 500, epoch=2, rewindLimits=[(0, 3)]))
    sim.observe(snapshot(5, 3, 100, epoch=2, fpDamageFresh=False))
    sim.observe(snapshot(6, 4, 100, epoch=2))
    sim.observe(snapshot(7, 4, 2000, pit=True, status=0, epoch=2))
    (r,) = store.manual_results(meeting(garage), 2**62)
    assert r["epoch"] == 2 and r["lapsUsed"] == 0 and strategy_profiles([r]) == {}
    assert not any(l["used"] for l in r["laps"])
    sim.observe(snapshot(1, 1, 0, pit=True, status=0, epoch=3, rewindLimits=[(0, 0)]))
    assert sim.phase == "idle" and store.manual_results(meeting(garage), 2**62) == []


def test_spa_recorded_flying_start(tmp_path):
    from pathlib import Path
    import f125_core

    directory = Path(__file__).resolve().parents[1] / "data/recordings/1796728887477241-39380becac585bc6"
    if not (directory / "manifest.json").is_file():
        pytest.skip("Spa FP1 recording is local")
    reader = f125_core.Replay(directory)
    sim = RaceSim(RacePlanStore(tmp_path).programmes)
    garage = reader.advance(50000)
    sim.arm(garage, f"{garage['uid']}/{garage['epoch']}")
    for at in range(50100, 528000, 100):
        raw_fp = reader.advance(at)
        sim.observe(raw_fp)
        if sim.phase == "complete":
            break
    view = sim.view(raw_fp)
    assert view["phase"] == "complete"
    assert [p["lap"] for p in view["points"]] == [1, 2, 3, 4]
    assert view["lapsUsed"] == view["total"] == 4
    assert sim.last["laps"][3]["gapAheadMinS"] < 1
    assert strategy_profiles([sim.last])[0]["playerLaps"] == 4
    first = sim.last["laps"][0]
    assert first["lineStart"] and first["used"] and first["ms"] == 106842
    assert first["fuelKg"] == pytest.approx(1.349, abs=.005)


def test_legacy_traffic_lap_retained_only_when_other_checks_pass():
    assert usable_lap({"used": False, "reasons": ["traffic"]})
    assert not usable_lap({"used": False, "reasons": ["invalid", "traffic"]})


def test_wire_garage_without_lapdata_and_live_ddus_share_one_arm(tmp_path, monkeypatch):
    import socket
    import struct

    from fastapi.testclient import TestClient
    from test_live_udp import packets

    from server import app

    monkeypatch.setenv("F125_UDP_HOST", "127.0.0.1")
    monkeypatch.setenv("F125_UDP_PORT", "0")
    wire = packets(2026)
    wire[1][35] = 1
    wire[1][694] = 79
    struct.pack_into("<II", wire[1], 670, 12, 34)
    with (
        TestClient(app) as client,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender,
    ):
        target = ("127.0.0.1", app.state.udp.port)
        sender.sendto(wire[1], target)
        with client.websocket_connect("/ws/live") as ws:

            def receive(fn):
                for _ in range(25):
                    msg = ws.receive_json()
                    if fn(msg):
                        return msg
                pytest.fail("Expected practice display")

            menu = receive(lambda m: m.get("practiceMenu"))["practiceMenu"]
            assert menu["raceSim"]["phase"] == "idle" and menu["raceSim"]["canStart"]
            ws.send_json({"type": "startRaceSim", "session": menu["session"]})
            receive(
                lambda m: (
                    (m["practiceMenu"] or {}).get("raceSim", {}).get("phase") == "armed"
                )
            )
            car = 29 + 57
            wire[2][car + 44] = 3
            for packet in wire.values():
                sender.sendto(packet, target)
            receive(
                lambda m: (
                    (m.get("frame") or {}).get("raceSim", {}).get("phase") == "running"
                )
            )
            # Fully returned to the garage; ensure we don't record subsequent unarmed laps.
            struct.pack_into("<H", wire[6], 29 + 59, 0)
            wire[2][car + 34] = 1
            wire[2][car + 44] = 0
            for pid in (2, 6):
                for offset in (19, 23):
                    struct.pack_into("<I", wire[pid], offset, 20)
                sender.sendto(wire[pid], target)
            result = receive(
                lambda m: (
                    (m.get("frame") or {}).get("raceSim", {}).get("phase") == "complete"
                )
            )
            assert result["frame"]["raceSim"]["lapsUsed"] == 0


def test_armed_baseline_changes_race_fuel_and_tyre_budget(tmp_path):
    import socket
    import struct
    from contextlib import closing
    from time import monotonic, sleep

    from test_live_udp import packets

    import f125_core

    service = RacePlanStore(tmp_path)
    fp = snapshot(1, 1, 0, pit=True, status=0)
    sim = RaceSim(service.programmes)
    sim.arm(fp, "42/1")
    sim.observe(snapshot(2, 1, 5000, status=3))
    for n, lap in enumerate(range(2, 6), 3):
        sim.observe(snapshot(n, lap, 75, fuel=18 - 1.5 * lap, wear=lap * 4))
    sim.observe(snapshot(7, 5, 5000, pit=True, status=0))
    wire = packets(2026, uid=99)
    wire[1][36] = fp["track"]
    wire[1][694] = 79
    struct.pack_into("<II", wire[1], 670, 2, 3)
    with (
        closing(f125_core.UdpReceiver("127.0.0.1", 0)) as receiver,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender,
    ):
        for packet in wire.values():
            sender.sendto(packet, ("127.0.0.1", receiver.port))
        end = monotonic() + 3
        while monotonic() < end:
            race = receiver.snapshot()
            if race.get("cars") and race["accepted"] >= len(wire):
                break
            sleep(0.01)
    car = next(c for c in race["cars"] if c["slot"] == race["player"])
    car.update(
        tyreSets=[(17, 0, True, 32, 0, True), (18, 0, True, 40, 0, False)],
        fuelKg=48,
        wheelWear=[15] * 4,
    )
    view = AdvisorView(service, directions=True)
    asyncio.run(view.prepare(race, tmp_path, time_ns() // 1_000_000))
    frame = view.render(race)
    assert frame["practiceEvidence"]["kgPerLap"] == 1.5
    assert frame["practiceEvidence"]["tyres"]["M"]["paceMs"] == 90000
    assert frame["practiceAdjustedLife"] and frame["fittedLife"] == 15
    assert frame["forecast"]
    assert not view.render(dict(race, weather=5)).get("practiceRaceFuelKg")
    car["completedWear"] = [[1] * 4] * 3
    assert "practiceAdjustedLife" not in view.render(race)

def test_rewind_reuses_line_sample_and_late_crossing_keeps_completed_time(tmp_path):
    sim = RaceSim(RacePlanStore(tmp_path).programmes)
    garage = snapshot(1, 1, 0, pit=True, status=0)
    sim.arm(garage, "42/1")
    sim.observe(snapshot(2, 1, 0, status=3))
    sim.observe(snapshot(3, 1, 90, fuel=8, wear=7))
    sim.observe(snapshot(4, 1, 500, fuel=7.9, wear=8))
    branch = dict(epoch=2, rewindLimits=[(0,3)])
    sim.observe(snapshot(5, 1, 300, fuel=7.8, wear=8, fpClock=3.3, **branch))
    end = snapshot(6, 2, 100, fuel=6.6, wear=11, fpClock=4, **branch)
    end["cars"][0].pop("fittedSetIndex")
    sim.observe(end)
    sim.observe(snapshot(7, 3, 1700, fuel=5, wear=15, fpClock=6, **branch))
    sim.observe(snapshot(8, 3, 2100, pit=True, status=0, **branch))
    result = sim.last
    assert result["total"] == 2 and result["lapsUsed"] == 1
    assert result["laps"][0]["fuelKg"] == pytest.approx(1.4)
    assert result["laps"][1]["fuelKg"] is None
