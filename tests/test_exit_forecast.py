"""Order, relative clocks and missing evidence, independent of any particular replay."""

import copy
import json
import sqlite3
import struct
from contextlib import closing
from itertools import product
from math import prod

import exit_scores
import pytest
import rejoin_scores
from test_rejoin_shadow import sample

import exit_forecast as timed
import f125_core
import rejoin_shadow


def car(slot, eta, pct, mate=None, work=2500, after=500):
    return {
        "slot": slot,
        "order": slot + 1,
        "mate": mate,
        "gap": eta,
        "eta": eta,
        "race_eta": None,
        "pit": pct,
        "work": work,
        "before": 0,
        "after": after,
        "penalty": 0,
        "phase": 0,
        "movement": 0,
    }


def test_compare_full_joint_grid_to_independent_exhaustive_reference():
    grid = [
        car(0, -2000, 51, 1),
        car(1, -1400, 28, 0, 2950),
        car(2, -1110, 37, 3),
        car(3, 0, 100, 2),
        car(4, 550, 89, 5, 1650),
        car(5, 1500, 15, 4),
        car(6, 21100, 64),
        car(7, 21500, 32),
    ]
    grid[3]["before"] = 200
    grid[0]["penalty"] = 1000
    mass = [0.0] * len(grid)
    behind = [0.0] * len(grid)
    conditional = [0.0] * len(grid)
    for flags in product((0, 1), repeat=len(grid)):
        weight = prod(
            (c["pit"] if chosen else 100 - c["pit"]) / 100
            for chosen, c in zip(flags, grid, strict=True)
        )
        if not weight:
            continue
        # Serve the two cars of each team in arrival order on one shared resource.
        available = {}
        exits = {}
        for c in sorted(grid, key=lambda x: (x["eta"], x["order"])):
            i = c["slot"]
            when = c["gap"]
            if flags[i]:
                pair = min(i, c["mate"]) if c["mate"] is not None else i
                start = c["eta"] + c["before"]
                end = (
                    max(start, available.get(pair, start))
                    + c["work"]
                    + c["penalty"]
                    + c["after"]
                )
                available[pair] = end
                when = end + 17000
            exits[i] = (when, c["order"])
        mass[sum(t < exits[3] for t in exits.values())] += weight
        for i, at in exits.items():
            if at > exits[3]:
                behind[i] += weight
                if flags[i]:
                    conditional[i] += weight * 100 / grid[i]["pit"]
    for order in (grid, grid[::-1], grid[2:] + grid[:2]):
        rank, average, band, dist, detail, worse = f125_core.exit_projection(
            order, 3, 20000, 3000
        )
        assert dist == pytest.approx(mass)
        assert average == pytest.approx(sum((i + 1) * p for i, p in enumerate(mass)))
        assert band[0] <= rank <= band[1]
        assert worse >= rank
        for slot, _, p, q in detail:
            assert abs(p / 1e6 - behind[slot]) <= 0.00000051
            assert abs(q / 1e6 - conditional[slot]) <= 0.00000051


@pytest.mark.parametrize(
    "update",
    [
        {"slot": 0},
        {"order": 1},
        {"order": 25},
        {"mate": 0},
        {"mate": 1},
        {"mate": 25},
        {"pit": 101},
        {"eta": 3600001},
        {"race_eta": 1000},
        {"race_eta": -3600001, "phase": 2, "pit": 100},
        {"gap": -3600001},
        {"work": 120001},
        {"phase": 1},
        {"phase": 5},
    ],
)
def test_native_invalid_progress_and_identity_are_rejected(update):
    with pytest.raises(ValueError):
        f125_core.exit_projection(
            [car(0, 0, 100), dict(car(1, 0, 50), **update)], 0, 20000, 3000
        )


def test_rivals_do_not_share_a_box_and_ties_preserve_road_order():
    me = car(0, 0, 100)
    second = car(1, 0, 100)
    assert f125_core.exit_projection([second, me], 0, 20000, 3000)[0] == 1
    second["work"] -= 1
    out = f125_core.exit_projection([me, second], 0, 20000, 3000)
    assert out[0] == 2 and all(check[1] == 0 for check in out[4])
    me.update(work=120000, phase=3)
    assert f125_core.exit_projection([me], 0, 20000, 3000)[5] == 1


def setup():
    raw, frame = sample()
    raw.update(
        track=4,
        length=5000,
        format=2025,
        laneClockMs=10000,
        laneProfile=(2500, 2100, 3400, 5000),
        weather=0,
    )
    for c in raw["cars"]:
        c.update(
            tyreDataPublic=True,
            driverStatus=4,
            age=3,
            teamKey=str(c["slot"]),
            raceGapMs=1000 * c["slot"],
            distance=4900,
            lastMs=90000,
        )
    return raw, frame


def advance(raw, ms=400, elapsed=100):
    raw["timingFrame"] += 1
    raw["timingMs"] += ms
    raw["laneClockMs"] += ms
    raw["cars"][0].update(pit=True, laneProgress=(elapsed, 0, False, (0, 0)))


def test_penalty_is_not_subtracted_twice_from_cumulative_stationary_time():
    item = dict(car(1, 0, 100), penalty=5000)
    timed.visit(item, (4500, 0, False, (2100, 0)))
    timed.visit(item, (5000, 0, False, (2600, 0)))
    assert item["penalty"] == 2400
    assert item["penalty"] + item["before"] == 5000


@pytest.mark.parametrize("at,expected", [(200, 8), (201, None)])
def test_current_rank_control_never_substitutes_a_later_packet(
    tmp_path, monkeypatch, at, expected
):
    def packet(tick, ms, position, lane):
        raw = bytearray(29 + 57)
        struct.pack_into("<fI", raw, 15, ms / 1000, tick)
        raw[29 + 32] = position
        raw[29 + 33] = 7
        raw[29 + 46] = int(lane)
        return raw

    (tmp_path / "manifest.json").write_text("{}", encoding="utf8")
    frames = [
        (100, packet(1, 100, 3, False)),
        (150, packet(2, 150, 4, True)),
        (at, packet(3, 200, 8, True)),
        (300, packet(4, 300, 10, False)),
    ]
    monkeypatch.setattr(exit_scores.packets, "window", lambda *args: iter(frames))
    q = {
        "tick": 1,
        "t": 100,
        "slot": 0,
        "lap": 7,
        "mask": 0,
        "prices": [],
        "exitOrder": {"clock": 100},
    }
    p = {"tick": 3, "t": 200, "exitOrder": {"clock": 200}}
    v = {"entryMs": 150, "exitMs": 300, "actual": 10}
    a, b = {"phase": "pre"}, {"phase": "released"}
    status, _ = exit_scores.clocks(tmp_path, {"id": "."}, v, q, [(a, q), (b, p)])
    assert status == "observed" and a["positionAtTick"] == 3
    assert b.get("positionAtTick") == expected
    assert b["gameLeadMs"] == 100


def test_different_entry_lap_preserves_gap_after_crossing_line_inside_lane():
    raw, frame = setup()
    me, rival, other = raw["cars"]
    me.update(distance=315)
    other.update(raceGapMs=40000)
    rival.update(
        pit=True,
        lap=9,
        raceGapMs=7200,
        laneProgress=(5800, 0, False, (0, 0)),
        laneOrigin=(8, 3100),
    )
    q = rejoin_shadow.quote(raw, frame, 3456)
    assert q
    a = timed.estimate(raw, frame, q, {})
    assert a.cars[1]["eta"] < -80000
    assert a.cars[1]["race_eta"] == 3100
    p = a.project(a.cars, a.clock)
    assert p["rank"] == 1 and p["otherLap"] == [(1, 3100)]
    rival["laneOrigin"] = (8, None)
    assert timed.estimate(raw, frame, q, {}) is None
    rival["accruedPitLossMs"] = 4100
    assert timed.estimate(raw, frame, q, {}).cars[1]["race_eta"] == 3100
    assert timed.estimate(raw, frame, dict(q, gapRecovery={"lane": [1]}), {}) is None
    rival["laneOrigin"] = (9, 3100)
    assert timed.estimate(raw, frame, q, {}).cars[1]["race_eta"] is None


def test_lapped_car_entering_during_our_visit_cannot_borrow_a_lap():
    raw, frame = setup()
    raw["cars"][1].update(lap=8, raceGapMs=92000)
    obs = rejoin_shadow.Observer(None)
    obs.observe(raw, frame, "replay", 3456)
    advance(raw)
    raw["cars"][1].update(
        pit=True,
        laneOrigin=(8, 999),
        laneProgress=(90, 0, False, (0, 0)),
        raceGapMs=999,
    )
    obs.observe(raw, frame, "replay", 3856)
    assert obs.lane_updates[-1]["exitOrder"]["otherLap"] == [(1, 92000)]


def test_reference_includes_only_public_normal_completed_work_and_separate_holds():
    raw, frame = setup()
    a, b, c = raw["cars"]
    a.update(
        laneSamples=[(2800, (150, 400)), (5800, (200, 1100))],
        wingDamage=100,
        servePenalty=True,
        penalties=[5, 0, 0],
    )
    b.update(laneSamples=[(2500, (0, 500))])
    c.update(laneSamples=[(2250, (0, 0))], tyreDataPublic=False, wingDamage=100)
    q = rejoin_shadow.quote(raw, frame, 3456)
    obj = timed.estimate(raw, frame, q, {})
    assert obj.ref.included == 2650 + 75 + 450
    me, rival, private = obj.cars
    assert (me["work"], me["penalty"], rival["work"], private["work"]) == (
        7800,
        5000,
        2500,
        2650,
    )
    timed.visit(me, (6900, 1400, False, (4800, 0)))
    assert (me["work"], me["before"], me["penalty"]) == (7800, 4800, 200)
    row = dict(me, penalty=5000)
    timed.visit(row, (9000, 2600, True, (5200, 900)))
    assert (row["work"], row["before"], row["after"], row["penalty"]) == (
        2600,
        5200,
        900,
        0,
    )


def test_freeze_gaps_and_replace_clocks_without_reading_current_player_position():
    raw, frame = setup()
    obs = rejoin_shadow.Observer(None)
    before = copy.deepcopy((raw, frame))
    obs.observe(raw, frame, "replay", 3456)
    assert before == (raw, frame)
    q = copy.deepcopy(obs.replay[0])
    assert q["projected"] == q["exitOrder"]["rank"] == 1
    advance(raw)
    raw["weather"] = 2
    raw["cars"][0].update(position=22, raceGapMs=500000)
    raw["cars"][1].update(pit=True, laneProgress=(50, 0, False, None))
    raw["cars"][2].update(result=7)
    obs.observe(raw, frame, "replay", 3856)
    update = obs.lane_updates[-1]
    assert exit_scores.driver(update, 1)["eta"] == 50
    assert update["exitOrder"]["rank"] == 1
    advance(raw, 1500, 1600)
    raw["cars"][0].update(laneProgress=(1600, 0, False, (700, 0)))
    raw["cars"][1].update(laneProgress=(1550, 0, False, (0, 0)))
    obs.observe(raw, frame, "replay", 5356)
    assert obs.lane_updates[-1]["exitOrder"]["rank"] == 2
    assert obs.replay == [q]
    assert timed.progress({"laneProgress": (500, 550, True, None)}) is None
    assert timed.progress({"laneProgress": (500, 350, True, (750, 800))}) is None


@pytest.mark.parametrize(
    "change",
    [
        {"epoch": 2},
        {"format": 2026},
        {"recordingId": "new"},
        {"player": 1},
        {"laneClockMs": 8000},
        {"safety": 1},
        {"weather": 3},
        {"uid": "75"},
        {"timingFrame": 25},
        {"track": 19},
        {"spectating": True},
        {"sessionType": 1},
        {"sessionType": 5},
        {"sessionType": 16},
        {"handoff": True},
        {"laneClockMs": None},
        {"laneClockMs": 19000},
    ],
)
def test_never_bridge_unknown_time_session_identity_or_flag(change):
    raw, frame = setup()
    obs = rejoin_shadow.Observer(None)
    obs.observe(raw, frame, "replay", 3456)
    advance(raw)
    raw.update(change)
    obs.observe(raw, frame, "replay", 3856)
    assert not obs.lane_updates
    assert obs.timer.anchor is None


def test_live_storage_and_same_publication_cutoff(tmp_path, monkeypatch):
    raw, frame = setup()
    dbpath = tmp_path / "evidence.db"
    obs = rejoin_shadow.Observer(dbpath)
    monkeypatch.setattr(rejoin_shadow.strategy_validation, "model_id", lambda: "fixed")
    times = iter([3500, 3950])
    monkeypatch.setattr(rejoin_shadow, "time_ns", lambda: next(times) * 1000000)
    with closing(sqlite3.connect(dbpath)) as db:
        rejoin_shadow.upgrade(db)
        db.commit()
        obs.observe(raw, frame, "live", None)
        obs.observe(raw, frame, "live", None)
        advance(raw)
        raw["cars"][0].update(laneProgress=(100, 50, True, None))
        obs.observe(raw, frame, "live", None)
        manifest = {"id": "rec", "durationMs": 5000, "startedMs": 0}
        lock = {"model": "fixed"}
        prices, error = rejoin_scores.live_recording(db, lock, manifest)
        assert error is None and len(prices) == 1
        in_lane, error = rejoin_scores.live_recording(db, lock, manifest, in_lane=True)
        assert error is None and len(in_lane) == 1 and not obs.dropped
        assert not rejoin_scores.select(prices, 3500, 0)
        assert rejoin_scores.select(prices, 3501, 0)
        assert not exit_scores.used_phases(in_lane, {"entryMs": 3700, "exitMs": 3950})
        assert exit_scores.used_phases(in_lane, {"entryMs": 3700, "exitMs": 3951}) == {
            "released": in_lane[0]
        }
        assert (
            rejoin_scores.live_recording(
                db, {"model": "foreign"}, manifest, in_lane=True
            )[1]
            == "different_model"
        )
        exit_scores.validate(prices[0], False)
        exit_scores.validate(in_lane[0], True)
        bad = json.loads(json.dumps(prices[0]))
        bad["exitOrder"]["mass"][0] += 0.01
        with pytest.raises(ValueError, match="exit order"):
            exit_scores.validate(bad, False)


def route_data():
    # A 400 m section takes 5 seconds on the road. A warm pit lane
    # traversal takes 21 seconds of travel (including launch) before work.
    return -100.0, 300.0, 21000, 20.0, 1000, 3, [250 * i for i in range(101)]


def test_common_merge_timing_keeps_arrival_and_service_separate():
    raw, frame = setup()
    raw["laneRoute"] = route_data()
    me, _, other = raw["cars"]
    other["distance"] = 3500
    obj = timed.estimate(raw, frame, rejoin_shadow.quote(raw, frame, 3456), {})
    assert obj.route.road_ms == 5000
    assert obj.cars[2]["gap"] == 17500
    assert obj.cars[2]["eta"] == 2000
    assert obj.project(obj.cars, 10000)["netMs"] == 18500
    # 10 s of movement, 2.5 s work and 1 s outside work. No charging the
    # stationary second again as movement. The terminal acceleration deficit
    # stays outstanding until the car is up to speed.
    me.update(lap=10, distance=100, speed=0)
    assert obj.route.moving_delta(me, (13500, 2500, True, (500, 500))) == 0
    assert obj.route.moving_delta(me, (14100, 2500, True, (500, 500))) == 600
    me.update(distance=140, speed=72)
    assert obj.route.moving_delta(me, (16500, 2500, True, (500, 500))) == 0
    assert obj.route.moving_delta(me, (16500, 2500, True, None)) == 0
    obj.route.road_gap(obj.cars[2], dict(other, lap=10, distance=301), 30000)
    assert obj.cars[2]["gap"] < 0
    assert timed.route_for(dict(raw, yellow=True), other) is None
    assert timed.route_for(dict(raw, safety=2), other) is None
    assert timed.route_for(raw, other) is None
    assert (
        timed.route_for(
            dict(raw, laneRoute=(*route_data()[:5], 1, route_data()[6])), raw["cars"][1]
        )
        is None
    )


def test_local_yellow_does_not_drop_clocks_or_resurrect_a_retired_driver():
    raw, frame = setup()
    raw["laneRoute"] = route_data()
    raw["cars"][1]["teamKey"] = raw["cars"][2]["teamKey"]
    obs = rejoin_shadow.Observer(None)
    obs.observe(raw, frame, "replay", 3456)
    advance(raw)
    raw["yellow"] = True
    raw["cars"][2]["result"] = 7
    obs.observe(raw, frame, "replay", 3856)
    assert exit_scores.driver(obs.lane_updates[-1], 1)["mate"] is None
    advance(raw, 400, 500)
    raw["yellow"] = False
    raw["cars"].pop()
    obs.observe(raw, frame, "replay", 4256)
    assert len(obs.lane_updates) == 2
    assert len(obs.latest_exit["mass"]) == 2
    advance(raw, 400, 900)
    raw["cars"].pop()
    obs.observe(raw, frame, "replay", 4656)
    assert obs.timer.anchor is None
    assert len(obs.lane_updates) == 2


def test_timing_feed_cannot_replace_a_lane_quote_with_an_older_one():
    raw, frame = setup()
    obs = rejoin_shadow.Observer(None)
    obs.observe(raw, frame, "replay", 3456)
    advance(raw)
    obs.observe(raw, frame, "replay", 3856)
    advance(raw, 400, 50)
    obs.observe(raw, frame, "replay", 4256)
    run = {"finalEpoch": 1, "laneUpdates": obs.lane_updates}
    # Native watch rejects a reversed lane timer. The scorer independently
    # rejects a tampered/out-of-order log even when it stayed on the branch.
    with pytest.raises(ValueError, match="Reversed visit"):
        exit_scores.updates(run, {(1, 441): obs.replay[0]})


def test_live_displays_only_the_current_lane_clock_and_expires_on_exit(tmp_path):
    raw, frame = setup()
    path = tmp_path / "record.db"
    obs = rejoin_shadow.Observer(path)
    with closing(sqlite3.connect(path)) as db, db:
        rejoin_shadow.upgrade(db)
    obs.observe(raw, frame, "live", None)
    assert obs.in_lane(raw) is None
    advance(raw)
    obs.observe(raw, frame, "live", None)
    assert obs.in_lane(raw)["rank"] == 1
    advance(raw, 400, 500)
    raw["cars"][0].update(laneProgress=(500, 300, False, (50, 0)))
    obs.observe(raw, frame, "live", None)
    assert obs.in_lane(raw)["workMs"] == 300
    assert obs.in_lane(raw)["holdMs"] == 50
    for change in (
        {"uid": "88"},
        {"epoch": 2},
        {"paused": True},
        {"spectating": True},
        {"safety": 2},
        {"recordingId": "rec2"},
        {"laneClockMs": 12500},
        {"laneClockMs": 9800},
        {"timingFrame": 1},
    ):
        assert obs.in_lane(dict(raw, **change)) is None
    raw["cars"][0].update(pit=False)
    assert obs.in_lane(raw) is None
    raw["cars"][0].update(pit=True, laneProgress=(0, 0, False, None))
    assert obs.in_lane(raw) is None
    assert not obs.dropped


def test_recover_never_forwards_inferred_gaps_or_crosses_a_missing_slot():
    raw, frame = setup()
    raw.pop("rejoinExposure")
    raw.update(
        unpricedApproach=(441, 0, 9, 0, 18777),
        boxNowPosition=None,
        passageGaps=[(1, 3200)],
    )
    raw["cars"][0]["raceGapMs"] = None
    raw["cars"][2].update(
        pit=True, laneProgress=(5100, 2000, True, (0, 260)), raceGapMs=None
    )
    original = copy.deepcopy((raw, frame))
    obs = rejoin_shadow.Observer(None)
    obs.observe(raw, frame, "replay", 3456)
    assert original == (raw, frame)
    assert obs.replay == []
    assert len(obs.lane_updates) == 1
    q = obs.lane_updates[0]
    assert q["gapRecovery"] == {"passage": [1], "lane": [2], "clock": []}
    assert exit_scores.driver(q, 1)["gap"] == 3200
    assert exit_scores.driver(q, 1)["pit"] == 0
    assert exit_scores.driver(q, 2)["eta"] == -6900
    assert q["exitOrder"]["rank"] == 3
    assert timed.recover(dict(raw, passageGaps=[]), frame, 3456) is None
    assert timed.recover(raw, dict(frame, session="other"), 3456) is None
    assert (
        timed.recover(dict(raw, rejoinExposure=(441, 0, 9, 0, 18777, 6)), frame, 3456)
        is None
    )
    advance(raw)
    raw.pop("unpricedApproach")
    obs.observe(raw, frame, "replay", 3856)
    assert not obs.replay
    assert exit_scores.driver(obs.lane_updates[1], 2)["eta"] == -5000
    assert obs.lane_updates[1]["exitOrder"]["anchor"] == 441
    lane = exit_scores.updates(
        {"finalEpoch": 1, "laneUpdates": obs.lane_updates}, {(1, 441): q}
    )
    row = {
        "entryMs": 3600,
        "exitMs": 12000,
        "id": "known",
        "uid": "74",
        "lap": 9,
        "class": "routine",
        "safety": 0,
        "track": 4,
        "actual": 4,
        "wet": False,
        "horizonMs": 0,
        "status": "stale",
    }
    assert exit_scores.additional({}, row, [q], lane)[0]["absError"] == 1
    assert not exit_scores.additional({}, dict(row, status="scored"), [q], lane)
    assert not exit_scores.additional({}, dict(row, entryMs=6000), [q], lane)
    assert not exit_scores.additional({}, row, [dict(q, issuedT=3600)], lane)


def test_a_recent_primary_price_precedes_a_secondary_gap_estimate():
    raw, frame = setup()
    obs = rejoin_shadow.Observer(None)
    obs.observe(raw, frame, "replay", 3456)
    raw.pop("rejoinExposure")
    raw.update(
        timingFrame=442,
        unpricedApproach=(442, 0, 9, 0, 18777),
        boxNowPosition=None,
        passageGaps=[(1, 500), (2, 900)],
        laneClockMs=10400,
    )
    obs.observe(raw, dict(frame, strategyTick=442), "replay", 3856)
    assert obs.timer.anchor.tick == 441 and not obs.timer.anchor.recovered
    assert obs.lane_updates == []
