"""Check shadow validation against known rank distributions and adverse timing."""

import json
import sqlite3
import struct
from contextlib import closing

import pytest
import rejoin_outcomes
import rejoin_scores as scoring
import strategy_prefix

import rejoin_shadow


def test_raw_overlap_requires_entry_and_exit_order_on_the_same_timeline():
    def frame(ms, tick, inside=(), positions=(1, 2, 3)):
        wire = bytearray(1285)
        struct.pack_into("<fI", wire, 15, ms / 1000, tick)
        for slot, pos in enumerate(positions):
            offset = 29 + 57 * slot
            wire[offset + 32 : offset + 34] = bytes([pos, 9])
            wire[offset + 45 : offset + 47] = bytes([2, slot in inside])
        return ms, wire

    q = price(11500, tick=7)
    pit = {"entryMs": 12000, "exitMs": 13000, "actual": 2}
    frames = [
        frame(11480, 7),
        frame(12000, 8, (0,)),
        frame(12500, 9, (0, 1, 2)),
        frame(13000, 10, (2,), (2, 1, 3)),
    ]
    row = rejoin_outcomes.overlap(frames, q, pit)
    assert row["sampleMs"] == 11480
    assert row["laneEntries"] == 2 and row["enteredAndBehind"] == 1
    assert rejoin_outcomes.overlap(frames[1:], q, pit)["check"] == "unmatched_frames"
    assert (
        rejoin_outcomes.overlap(frames, q, dict(pit, actual=3))["check"]
        == "unmatched_frames"
    )
    assert (
        rejoin_outcomes.overlap([frame(11480, 7, (1,)), *frames[1:]], q, pit)["check"]
        == "prior_entry"
    )
    assert (
        rejoin_outcomes.overlap([*frames[:2], frame(12500, 4)], q, pit)["check"]
        == "stream_change"
    )


import strategy_review


def price(t=11500, **kwargs):
    # Rank 4 if neither behind stops, rank 3 if one does, rank 2 if both.
    p = {
        "t": t,
        "tick": t // 20,
        "epoch": 1,
        "slot": 0,
        "lap": 9,
        "safety": 0,
        "base": 4,
        "mask": 6,
        "prices": [[1, 50], [2, 50]],
        "lossMs": 20198,
        "projected": 3,
        "mean": 3,
        "range": [2, 4],
        "gainMass": [0.25, 0.5, 0.25],
    }
    return {**p, **kwargs}


def case(prices, actual=3, **kwargs):
    stop = {
        "class": "routine",
        "entryMs": 12000,
        "exitMs": 33500,
        "observed": actual,
        "safety": 0,
        "wet": False,
        "lap": 9,
        "recalculated": 4,
    }
    return {
        "id": "race",
        "track": 19,
        "uid": "one",
        "review": {"pits": [{**stop, **kwargs}]},
        "finalEpoch": 1,
        "rejoinShadow": prices,
    }


def test_timing_publication_and_older_queries_cannot_use_future_frames():
    run = case(
        [
            price(2000),
            price(5000),
            price(11000),
            price(12000),
            price(13000),
            price(11900, issuedT=12000),
            price(7000, issuedT=7001),
        ]
    )
    rows = list(scoring.visits(run))
    assert [r["t"] for r in rows] == [11000, 5000, 2000]
    assert all(r["status"] == "scored" for r in rows)
    assert [r["ageMs"] for r in rows] == [1000, 2000, 0]
    assert next(scoring.visits(case([price(9999)])))["status"] == "stale"
    assert next(scoring.visits(case([price(12000)])))["status"] == "no_pre_entry_quote"
    assert (
        next(scoring.visits(case([price(11000), price(lap=10)])))["status"]
        == "different_lap"
    )
    assert next(scoring.visits(case([price()], safety=1)))["status"] == "flag_change"
    assert next(scoring.visits(case([price()], exitMs=None)))["status"] == "incomplete"
    assert next(scoring.visits(case([price()], actual=None)))["status"] == "incomplete"


def test_retained_branch_only_and_one_measurement_per_physical_stop():
    run = case([price(11100, tick=22), price(tick=23)])
    run.update(finalEpoch=3, rewindLimits=[[2, 27], [3, 22]])
    assert next(scoring.visits(run))["tick"] == 22
    run["rewindLimits"] = []
    assert next(scoring.visits(run))["status"] == "no_pre_entry_quote"
    run["review"]["pits"] *= 2
    with pytest.raises(ValueError, match="Duplicate pit"):
        list(scoring.visits(run))
    with pytest.raises(ValueError, match="Duplicate rejoin"):
        list(scoring.visits(case([price(), price()])))


def test_ranked_probability_and_fallback_are_counted_by_session(tmp_path):
    assert scoring.ranked_score(7, [1], 3) == 4
    assert scoring.ranked_score(1, [1], 24) == 23
    assert scoring.ranked_score(4, [0.25, 0.5, 0.25], 3) == 0.125
    a = case([price()])
    b = case([price()], actual=4)
    b.update(uid="two", id="b", track=5)
    c = case(
        [price(projected=4, mean=4, prices=[], range=[4, 4], gainMass=[1])], actual=2
    )
    c.update(id="c", track=19)
    d = case([price()], actual=2)
    d.update(id="d", uid="three")
    d["review"]["pits"][0]["class"] = "long_service"
    result = scoring.report([a, b, c, d], tmp_path, {})["horizons"]["0"]
    normal = result["routine"]
    assert normal["maeByRace"]["base"] == 0.75
    assert normal["maeByRace"]["trial"] == 1
    assert normal["maeByRace"]["groups"] == 2
    assert (
        normal["byVisit"]["better"]
        == normal["byVisit"]["worse"]
        == normal["byVisit"]["same"]
        == 1
    )
    assert (
        normal["byVisit"]["exposedCars"] == 6 and normal["byVisit"]["pricedCars"] == 4
    )
    assert result["otherCircuitsRoutine"]["maeByRace"]["groups"] == 1
    assert result["all"]["maeByRace"]["rows"] == 4
    for bad in (
        price(gainMass=[0.2, 0.1, 0.2]),
        price(gainMass=[0.4, 0.2, 0.4]),
        price(projected=2),
        price(range=[3, 4]),
        price(prices=[[1, 50], [1, 50]]),
        price(mean=2),
    ):
        with pytest.raises(ValueError, match="Invalid rejoin"):
            scoring.check_quote(bad)


def test_evidence_changes_are_not_masked(tmp_path):
    data = case([price(11600)])
    data.update(
        protocol="blind-400ms-v1",
        ticks=86,
        durationMs=34000,
        model="one",
        excludedSeeds=0,
        rewindLimits=[],
        kind=16,
        manifest="same",
        mfdRequests=[],
    )
    data["review"]["validation"] = [{"model": "one", "rank": 7}]
    baseline = {k: v for k, v in data.items() if k != "rejoinShadow"}
    new = dict(
        data,
        model="two",
        review=dict(data["review"], validation=[{"model": "two", "rank": 7}]),
    )

    def compare(other):
        return scoring.compare({"race": baseline}, {"race": other}, tmp_path)

    assert compare(new)["existingOutputsIdentical"]
    for bad in (
        dict(new, mfdRequests=[["changed"]]),
        dict(new, review=dict(new["review"], validation=[{"model": "two", "rank": 6}])),
    ):
        with pytest.raises(ValueError, match="Existing outputs"):
            compare(bad)
    with pytest.raises(ValueError, match="Off-cadence"):
        compare(dict(new, rejoinShadow=[price(11500)]))
    full = dict(
        new,
        errors=[],
        ticks=30,
        official=None,
        rivalForecasts=0,
        rivalDigests=[],
        lapStats=[],
        commits=[],
        radioLinks=[],
        alerts=[],
        rejoinShadow=[price(11600), price(12000)],
    )
    cut = dict(full, rejoinShadow=[price(11600)])
    assert strategy_prefix.compare(full, cut, 11600)["rejoinShadow"] == 1
    with pytest.raises(ValueError, match="rejoinShadow"):
        strategy_prefix.compare(full, dict(cut, rejoinShadow=[]), 11600)


def test_live_scoring_uses_frozen_snapshot_and_rejects_changed_reconnect(
    tmp_path, monkeypatch
):
    lock = {"model": "one", "scorer": "score"}
    path = tmp_path / "gp-strategy.sqlite3"
    manifest = {"startedMs": 100000, "durationMs": 40000, "id": "race"}
    register = [{"id": "race", "uid": "a", "track": 19, "status": "logged"}]

    def add(name, model, p, issued):
        with closing(sqlite3.connect(path)) as db, db:
            rejoin_shadow.upgrade(db)
            db.execute(
                "INSERT INTO rejoin_prices VALUES(?,?,?,?,?,?,?)",
                (name, p["epoch"], p["tick"], p["t"], issued, model, json.dumps(p)),
            )
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name / "manifest.json").write_text(
            json.dumps(dict(manifest, id=name)), encoding="utf8"
        )

    monkeypatch.setattr(strategy_review, "final_snapshot", lambda *args: {"epoch": 1})
    monkeypatch.setattr(
        strategy_review, "recording_review", lambda p: case([])["review"]
    )
    add("race", "one", price(), 111950)
    add("race", "one", price(11990), 112000)
    result = scoring.prospective(tmp_path, lock, tmp_path / "scores", register)
    assert result["routine"]["rows"] == 1 and result["routine"]["base"] == 1
    assert result["routine"]["trial"] == 0
    assert "11500" in (tmp_path / "scores/visits.csv").read_text(encoding="utf8")
    add("race2", "changed", price(), 111900)
    register.append(dict(register[0], id="race2"))
    result = scoring.prospective(tmp_path, lock, tmp_path / "mixed", register)
    assert result["recordings"] == {"ineligible_session_part": 1, "different_model": 1}
    assert result["routine"]["rows"] == 0
    add("race", "one", price(11940), 143000)
    with closing(sqlite3.connect(path)) as db:
        assert scoring.live_recording(db, lock, manifest) == ([], "invalid_time")
