"""Shadow decisions may be scored, never chosen or used to re-price the plan."""

import copy
import json
import sqlite3
from contextlib import closing
from itertools import product

import pytest

import f125_core
import rejoin_shadow as shadow
import strategy_trace


def sample():
    a = {"name": "User", "slot": 0, "lap": 9, "result": 2, "position": 1, "pit": False}
    b = dict(a, name="Left", slot=1, position=2)
    c = dict(a, name="Next", slot=2, position=3)
    raw = {
        "uid": "74",
        "epoch": 1,
        "recordingId": "rec",
        "timingMs": 3456,
        "timingFrame": 441,
        "sessionType": 15,
        "totalLaps": 20,
        "player": 0,
        "safety": 0,
        "cars": [a, b, c],
        "rejoinExposure": (441, 0, 9, 0, 18777, 6),
        "boxNowPosition": 3,
    }
    p = {
        "driverLap": 9,
        "stopProbabilities": [(1, 96), (2, 4)],
        "probability": [80, 98, 100],
    }
    frame = {
        "mode": "race",
        "lap": 9,
        "session": "74/1",
        "automaticStrategy": True,
        "strategyTick": 441,
        "boxNowPosition": 3,
        "forecast": {"rivals": {"LEF": p, "NEX": dict(p, probability=[70, 91, 99])}},
    }
    return raw, frame


def test_rust_shadow_is_the_exact_distribution_not_a_rounded_stop_count():
    prices = [(0, 25), (4, 99), (7, 80), (10, 2), (12, 50)]
    mask = sum(1 << n for n, _ in prices)
    rank, mean, interval, mass = f125_core.rejoin_projection(9, mask, prices)
    expected = [0.0] * (len(prices) + 1)
    for stops in product((False, True), repeat=len(prices)):
        weight = 1.0
        for stop, (_, pct) in zip(stops, prices, strict=True):
            weight *= (pct if stop else 100 - pct) / 100
        expected[sum(stops)] += weight
    assert mass == pytest.approx(expected)
    assert sum(mass) == pytest.approx(1.0)
    assert mean == pytest.approx(9 - sum(p / 100 for _, p in prices))
    assert interval[0] <= rank <= interval[1]
    assert json.loads(json.dumps(interval)) == list(interval)
    assert f125_core.rejoin_projection(3, 6, [(2, 0), (1, 0)])[0] == 3


@pytest.mark.parametrize(
    ("rank", "mask", "prices"),
    [
        (0, 0, []),
        (25, 0, []),
        (2, 3, []),
        (3, 1 << 24, []),
        (3, 1, [(0, 101)]),
        (3, 1, [(0, 33), (0, 44)]),
        (3, 1, [(1, 22)]),
        (3, 1, [(32, 1)]),
    ],
)
def test_invalid_native_inputs_are_rejected(rank, mask, prices):
    with pytest.raises(ValueError):
        f125_core.rejoin_projection(rank, mask, prices)


def test_missing_private_mismatched_and_already_pitting_cars_keep_baseline():
    raw, frame = sample()
    snapshot = copy.deepcopy((raw, frame))
    result = shadow.quote(raw, frame, 4000)
    assert result["projected"] == 1 and result["mean"] == 1.5
    assert result["gainMass"] == pytest.approx([0.06, 0.38, 0.56])
    assert (raw, frame) == snapshot
    for extra in (
        {"tyreDataPublic": False},
        {"pit": True},
        {"driverStatus": 2},
        {"lap": 10},
        {"result": 3},
    ):
        changed = copy.deepcopy(raw)
        changed["cars"][2].update(extra)
        assert shadow.quote(changed, frame, 4000)["prices"] == [(1, 80)]
    for extra in (
        {"driverLap": 8},
        {"stopProbabilities": []},
        {"probability": None},
        {"probability": [101, 100, 100]},
    ):
        changed = copy.deepcopy(frame)
        changed["forecast"]["rivals"]["LEF"].update(extra)
        assert shadow.quote(raw, changed, 4000)["prices"] == [(2, 70)]
    untouched = shadow.quote(raw, dict(frame, forecast=None), 4000)
    assert untouched["projected"] == untouched["base"] == 3 and not untouched["prices"]


def test_no_stale_or_cross_branch_quote():
    raw, frame = sample()
    for extra in (
        {"epoch": 2},
        {"paused": True},
        {"spectating": True},
        {"handoff": True},
        {"safety": 1},
        {"timingFrame": 442},
        {"sessionType": 3},
        {"totalLaps": 9},
        {"boxNowPosition": 2},
    ):
        assert shadow.quote(dict(raw, **extra), frame, 4000) is None
    assert shadow.quote(raw, dict(frame, strategyTick=443), 4000) is None
    assert shadow.quote(raw, dict(frame, raceFinished=True), 4000) is None
    raw["cars"][0]["pit"] = True
    assert shadow.quote(raw, frame, 4000) is None


def test_saved_before_plan_selection_with_reconnect_and_replay_isolation(tmp_path):
    path = tmp_path / "gp-strategy.sqlite3"
    raw, frame = sample()
    with closing(sqlite3.connect(path)) as db, db:
        strategy_trace.upgrade(db)
    observer = strategy_trace.Recorder(path)
    observer.observe(frame, raw=raw)
    strategy_trace.Recorder(path).observe(dict(frame, forecast=None), raw=raw)
    observer.observe(frame, raw=raw, origin="replay", elapsed=3600)
    observer.observe(frame, raw=raw, origin="replay", elapsed=4000)
    assert [r["t"] for r in observer.rejoin.replay] == [3600]
    with closing(sqlite3.connect(path)) as db:
        [row] = db.execute(
            "SELECT recording,epoch,tick,at_ms,detail FROM rejoin_prices"
        ).fetchall()
        assert row[:4] == ("rec", 1, 441, 3456)
        quote = json.loads(row[4])
        assert quote["projected"] == 1 and "actual" not in quote
        assert not db.execute("SELECT 1 FROM strategy_trace").fetchall()
        db.execute("BEGIN IMMEDIATE")
        observer.observe(
            dict(frame, strategyTick=442),
            raw=dict(raw, timingFrame=442, rejoinExposure=(442, 0, 9, 0, 18777, 6)),
        )
        assert observer.rejoin.dropped == 1
