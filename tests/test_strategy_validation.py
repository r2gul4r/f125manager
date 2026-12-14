"""Negative controls for replay, held-out scoring, event timing and plan selection."""

import json
import socket
import sqlite3
import struct
from collections import Counter
from contextlib import closing
from time import monotonic, sleep
from unittest.mock import Mock

import pytest
import strategy_evaluation as scoring
import strategy_future as future
import strategy_integrity as integrity
import strategy_prefix as prefix
import strategy_scores as scores
from fastapi.testclient import TestClient
from test_live_udp import packets
from test_strategy_journal import raw

import f125_core
import server
import strategy_review
import strategy_trace
import strategy_validation as validation
from demo_strategy import Plan
from race_strategy import RacePlanStore, gp_key

HARD = [{"lap": 13, "tyre": "H"}]
STOP = {
    "auditLaneMs": 21000,
    "auditHoldsMs": [100, 400],
    "auditServiceVerified": True,
    "routineBoundsMs": (2240, 3370),
    "delayFloorMs": 500,
    "serviceMs": 2900,
    "actual": 6,
    "tyreChanged": True,
    "serviceDelayed": False,
    "entryMs": 100,
    "exitMs": 21100,
    "repairs": [],
}


@pytest.mark.parametrize(
    ("delta", "label"),
    [
        ({}, "routine"),
        ({"serviceMs": 3870}, "long_service"),
        ({"serviceMs": 3869}, "unknown"),
        ({"serviceMs": 5100, "serviceDelayed": False}, "long_service"),
        ({"auditHoldsMs": [80, 2654]}, "extended_wait"),
        ({"auditHoldsMs": [1900, 510], "serviceMs": 5200}, "long_service_and_wait"),
        ({"serviceMs": 6200, "wingRepair": True}, "repair"),
        ({"serviceMs": 6200, "penalty": True}, "penalty"),
        ({"serviceMs": 6200, "safetyChanged": True}, "flag_change"),
        ({"auditServiceVerified": False}, "unknown"),
        ({"auditHoldsMs": None}, "unknown"),
        ({"auditLaneMs": 1500}, "unknown"),
        ({"exitMs": None}, "incomplete"),
    ],
)
def test_separate_telemetry_from_cause(delta, label):
    stop = validation.classify_visit({**STOP, **delta})
    assert stop["class"] == label
    if stop["movingMs"] is not None:
        assert (
            sum(stop[k] for k in ("serviceMs", "beforeMs", "afterMs", "movingMs"))
            == stop["laneMs"]
        )


def test_blind_reader_filters_future_unknown_and_own_history_and_manifest_results(
    tmp_path,
):
    profile = {"series": "F1", "experience": 1, "mode": 79}
    seeds = [
        {
            "condition": {
                "format": 2026,
                "track": 3,
                "profile": profile,
                "safety": 0,
                "work": "Tyres",
            },
            "service": 2900,
            "origin": origin,
        }
        for origin in (None, [9, 0], [1, 5], [8, 99], [7, 100], [2, 101])
    ]
    manifest = {
        "version": 8,
        "uid": "1",
        "id": "test",
        "startedMs": 100,
        "format": 2026,
        "pitLossMs": 17000,
        "durationMs": 100,
        "chunks": 1,
        "packets": 1,
        "epoch": 0,
        "observationSeeds": seeds,
        "stops": [
            {
                "epoch": 0,
                "lap": 4,
                "entryMs": 20,
                "predicted": 17,
                "actual": 12,
                "exitMs": 90,
            }
        ],
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    raw_data = b"F125RAW1" + struct.pack("<QH", 100, 1) + b"\x00"
    # Single uncompressed block in a zstd frame.
    packed = (
        b"\x28\xb5\x2f\xfd\x20"
        + bytes([len(raw_data)])
        + ((len(raw_data) << 3) | 1).to_bytes(3, "little")
        + raw_data
    )
    (tmp_path / "00000000.zst").write_bytes(packed)
    original = f125_core.Replay(tmp_path)
    blind = f125_core.Replay.for_validation(tmp_path)
    assert original.prior_count == 6 and blind.prior_count == 1
    assert original.advance(90)["pitComparisons"][0][2] == 12
    assert not blind.advance(90)["pitComparisons"]
    assert not blind.advance(20)["pitComparisons"]
    assert json.loads((tmp_path / "manifest.json").read_bytes()) == manifest


def sample(**kwargs):
    row = {
        "t": 1200,
        "epoch": 1,
        "lap": 12,
        "tick": 110,
        "pos": 3,
        "rank": 2,
        "fitted": 17,
        "strategy": HARD,
        "visits": 0,
        "held": True,
        "auto": True,
        "available": True,
    }
    return {**row, **kwargs}


def run(*rows):
    return {
        "id": "r",
        "uid": "u",
        "startedMs": 1,
        "finalEpoch": 2,
        "track": 6,
        "official": {"status": 3, "position": 5},
        "outcome": {"rank": 5, "fitted": [17, 18], "stops": HARD},
        "lapStats": list(rows),
        "rewindLimits": [[0, 115]],
        "review": {"pits": [{"lap": 13, "entryMs": 1800, "class": "long_service"}]},
    }


def test_keep_diverging_and_missing_prices_but_never_impute_real_gain():
    a = run(sample())
    b = run(sample(strategy=[], rank=1), sample(epoch=2, lap=13, t=1600, rank=4))
    changed, missing = list(scoring.prices({"r": a}, {"r": b}))
    assert changed["different"] and changed["baseError"] == 3
    assert changed["trialStatus"] == "other_path" and changed["trialError"] is None
    assert not changed["scoredPair"] and changed["pitGroup"] == "long_service"
    assert missing["baseStatus"] == "missing" and missing["trialError"] == 1
    assert not missing["scoredPair"]
    assert scoring.rank_metrics([changed, missing])["maeByRace"]["trial"] is None


def test_retained_price_survives_and_superseded_or_late_prices_do_not_score():
    actual = run(
        sample(),
        sample(t=1400, tick=117),
        sample(t=1500, epoch=2),
        sample(t=1800, epoch=2, lap=13),
    )
    rows = list(scoring.prices({"r": actual}, {"r": actual}))
    assert [x["baseStatus"] for x in rows] == [
        "observed",
        "rewound",
        "observed",
        "late",
    ]
    assert [x["scoredPair"] for x in rows] == [True, False, False, False]
    assert scoring.branch_status({"epoch": 1}, actual) == "unverified_branch"
    deeper = dict(actual, finalEpoch=3, rewindLimits=[[0, 115], [120, 104]])
    assert scoring.branch_status(sample(), deeper) == "rewound"
    assert scoring.branch_status(sample(tick=104), deeper) == "retained"
    invalid = run(sample(tick=112))
    with pytest.raises(ValueError, match="Different telemetry"):
        list(scoring.prices({"r": actual}, {"r": invalid}))


def test_repeated_laps_do_not_overweight_one_race_or_stop():
    rows = [{"uid": "a", "base": 1, "trial": 0}] * 50 + [
        {"uid": "b", "base": 0, "trial": 1}
    ]
    metric = scoring.aggregate(rows, interval=True)
    assert metric["base"] == metric["trial"] == 0.5
    assert metric["pairedDelta95"] == [-1, 1]
    both = run(sample(lap=9), sample(lap=12, t=1500, rank=4))
    cases = list(scoring.prices({"r": both}, {"r": both}))
    report = scoring.rank_metrics(cases)
    assert report["prePit"]["rows"] == 2
    assert report["lastByClass"]["long_service"]["rows"] == 1
    assert report["lastByClass"]["long_service"]["trial"] == 1


def test_only_the_driven_side_of_a_change_is_graded():
    data = run()
    data["review"]["changes"] = [{"revision": 2}]
    data["commits"] = [
        {
            "t": 1100,
            "epoch": 1,
            "served": False,
            "lap": 12,
            "tyre": 17,
            "visits": 0,
            "revision": 2,
            "stops": [],
            "was": HARD,
            "reason": "weather",
            "after": 2,
            "hold": 4,
        }
    ]
    [decision] = list(scoring.decisions(data))
    assert decision["holdError"] == 1 and decision["planError"] is None
    assert decision["simulatedPlaces"] == 2 and decision["planStatus"] == "other_path"


def test_saved_live_price_is_frozen_before_outcome_and_rewind_archives_it(tmp_path):
    store = RacePlanStore(tmp_path)
    snap = raw()
    gp = gp_key(snap, False)
    store.commit(gp, "87/1", Plan("M", ((13, "H"),)), decision=(8, 500, "A"))
    snap.update(recordingId="file", timingMs=6000)
    snap["cars"][0].update(
        result=2, pit=False, lap=12, compound=17, pitStops=0, stints=[(255, 17)]
    )
    for car in snap["cars"]:
        car["name"] = ""
    snap["cars"][1].update(
        name="Rival", result=2, pit=False, lap=12, compound=17, pitStops=0,
        tyreDataPublic=True, stints=[(255, 17)]
    )
    frame = {
        "mode": "race",
        "session": "87/1",
        "lap": 12,
        "strategyClock": 6000,
        "strategyTick": 9000,
        "planRevision": store.revision,
        "holdingPlan": True,
        "automaticStrategy": True,
        "acceptedStops": HARD,
        "acceptedFinishPosition": 2,
        "forecast": {
            "acceptedAvailable": True,
            "acceptedExpectation": {"rank": 2.125},
            "rivals": {"RIV": {
                "nextPitLap": 13, "probability": [10, 80, 95],
                "expectedStops": 1, "stopProbabilities": [(1, 82), (2, 18)],
            }},
        },
    }
    for visibility in (False, None):
        private = [dict(c, tyreDataPublic=visibility) for c in snap["cars"]]
        assert validation.prediction(frame, dict(snap, cars=private), "live")["rivals"] == []
    store.trace.observe(frame, raw=snap)
    # New recorder instance emulates reconnect and a new price for the same lap.
    strategy_trace.Recorder(store.path).observe(
        dict(frame, acceptedFinishPosition=6), raw=snap
    )

    def read():
        with closing(sqlite3.connect(store.path)) as db:
            return strategy_trace.read(db, gp, "87").get(store.revision, [])

    [event] = read()
    assert event["kind"] == "forecast" and event["detail"]["rank"] == 2
    assert event["detail"]["issuedMs"] and "actual" not in event["detail"]
    [rival] = event["detail"]["rivals"]
    assert rival["countProb"] == [[1, 82], [2, 18]]
    assert not {"actual", "total"}.intersection(rival)
    final = raw(tick=18000)
    final["cars"][1]["pit"] = False
    final.update(
        recordingId="file", finalClassification={"slot": 0, "status": 3, "position": 5}
    )
    price = dict(event["detail"], revision=store.revision)
    [checked] = validation.review_prices([price], final, [])
    assert checked["finishError"] == 3
    assert checked["expectedRank"] == 2.125
    assert future.expected_error(checked) == 2.875
    assert future.expected_error(dict(checked, status="other_path")) is None
    assert future.expected_error(dict(checked, expectedRank=None)) is None
    assert future.expected_error(dict(checked, status="late")) is None
    [scored] = checked["rivals"]
    assert (scored["actual"], scored["total"]) == (13, 1)
    assert scoring.count_loss(scored) == pytest.approx(2 * .18**2)
    assert not validation.review_prices([price], dict(final, recordingId="other"), [])
    assert not validation.prediction(frame, final, "live")
    store.rewind(raw(2, 8500), {"lap": 11, "currentMs": 7000}, 8500)
    assert not read()


def test_future_lock_excludes_old_weekends_and_replays_and_is_create_only(tmp_path):
    dest = tmp_path / "model.json"
    lock = future.freeze(tmp_path, dest)
    with pytest.raises(FileExistsError):
        future.freeze(tmp_path, dest)
    lock.update(knownUids=["old"], knownMeetings=["previous"], cutoffMs=100)
    m = {"uid": "new", "startedMs": 101, "durationMs": 1200}
    assert future.eligible(lock, m, {"next"}) is None
    assert future.eligible(lock, m, {"previous"}) == "known_meeting"
    assert future.eligible(lock, m, {"live/2026/1/session/1"}) == "unverified_meeting"
    assert future.eligible(lock, m, {"replay/2026/1/2/3"}) == "unverified_meeting"
    assert future.eligible(lock, dict(m, uid="old"), {"next"}) == "known_session"
    assert future.eligible(lock, dict(m, startedMs=100), {"next"}) == "before_freeze"
    p = {"model": lock["model"], "origin": "live", "t": 800, "issuedMs": 901}
    for extra, reason in (
        ({"origin": "replay"}, "replay"),
        ({"model": "later"}, "different_model"),
        ({"issuedMs": 2000}, "invalid_time"),
        ({"t": 1201}, "invalid_time"),
        ({}, None),
    ):
        assert (
            future.live_prices(lock, m, {"validation": [{**p, **extra}]})[1] == reason
        )


def test_prospective_count_and_horizon_scores_need_their_own_evidence():
    price = {
        "lap": 7,
        "slot": 2,
        "actual": 10,
        "at": 9,
        "count": 1,
        "countProb": [[1, 55], [2, 45]],
        "prob": [5, 25, 80],
    }
    early = future.rival_metrics("test", price)
    assert early["hitPct"] == 100
    assert early["brier1"] == pytest.approx(0.0025)
    assert early["brier3"] == pytest.approx(0.0625)
    assert early["brier5"] == pytest.approx(0.04)
    assert early["countHitPct"] is early["countLoss"] is None
    known = future.rival_metrics("test", dict(price, total=2))
    assert known["countHitPct"] == 0
    assert known["countLoss"] == pytest.approx(2 * 0.55**2)
    flag = future.rival_metrics("test", dict(price, total=1, actual=None, at=None))
    assert flag["countHitPct"] == 100 and flag["hitPct"] is None
    assert flag["brier5"] == pytest.approx(0.64)


def test_only_first_frozen_live_price_scores_and_mixed_session_is_excluded(
    tmp_path, monkeypatch
):
    lock = future.freeze(tmp_path, tmp_path / "lock.json")
    lock["cutoffMs"] = 200
    with closing(sqlite3.connect(tmp_path / "gp-strategy.sqlite3")) as db:
        db.execute("CREATE TABLE sessions (uid TEXT, gp TEXT)")
        db.executemany(
            "INSERT INTO sessions VALUES (?,?)",
            [("x", "live/2026/1/2/3"), ("y", "live/2026/1/2/4")],
        )
        db.commit()
    data = {}
    for name, uid, start in (
        ("one", "x", 300),
        ("plus", "x", 3300),
        ("two", "y", 6500),
    ):
        d = tmp_path / name
        d.mkdir()
        m = {
            "id": name,
            "uid": uid,
            "startedMs": start,
            "durationMs": 2400,
            "sessionType": 15,
            "track": 1,
        }
        (d / "manifest.json").write_text(json.dumps(m))
        c = {
            "issuedMs": start + 410,
            "t": 400,
            "origin": "live",
            "model": lock["model"],
            "lap": 6,
            "revision": 1,
            "strategy": HARD,
            "rank": 2,
            "status": "observed",
            "finishError": 3,
            "pitGroup": "routine",
            "rivals": [
                {
                    "slot": 1,
                    "lap": 6,
                    "actual": 8,
                    "at": 8,
                    "prob": [5, 70, 95],
                    "count": 1,
                    "countProb": [[1, 80], [2, 20]],
                    "total": 1,
                },
                {
                    "slot": 2, "lap": 6, "actual": 6, "at": None,
                    "prob": [100, 100, 100], "count": None, "countProb": None, "total": 2,
                },
            ],
        }
        data[name] = {
            "pits": [{"lap": 13, "entryMs": 1800}],
            "validation": [
                c,
                dict(c, issuedMs=start + 900, t=800, rank=5, finishError=0, revision=2),
            ],
        }
    data["plus"]["validation"][0]["model"] = "changed"
    # A later valid price cannot replace the first fallback for this driver/lap.
    late = data["two"]["validation"][1]
    late["rivals"] = [dict(late["rivals"][0], slot=2, count=2, total=2)]
    monkeypatch.setattr(future, "recording_review", lambda path: data[path.name])
    report = future.score(tmp_path, lock, tmp_path / "results")
    assert report["recordings"] == {
        "ineligible_session_part": 1,
        "different_model": 1,
        "logged": 1,
    }
    assert report["allRevisions"] == 2 and report["sampledLaps"] == 1
    assert report["maeByRace"] == {"sessions": 1, "rows": 1, "value": 3}
    assert report["rivalTimingWithinOnePct"]["value"] == 100
    assert report["rivalMissingModel"] == 1
    assert report["rivalTimingWithinOnePct"]["rows"] == 1
    assert report["rivalBrier3"]["value"] == 0.09
    assert report["rivalCountLoss"] == {"sessions": 1, "rows": 1, "value": 0.08}
    assert report["rivalCountByActual"]["1"]["value"] == 100
    assert report["rivalCountByActual"]["2"]["value"] is None
    with pytest.raises(ValueError, match="frozen"):
        future.score(tmp_path, dict(lock, scorer="post-hoc"), tmp_path / "changed")
    # The snapshot predates pit entry but actual publication did not.
    data["two"]["validation"][0]["issuedMs"] = m["startedMs"] + 1800
    checked, _ = future.live_prices(lock, m, data["two"])
    assert checked[0]["status"] == "late" and checked[0]["finishError"] is None
    checked, _ = future.live_prices(lock, m, dict(data["two"], pits=[]))
    assert (
        checked[0]["status"] == "unverified_entry" and checked[0]["finishError"] is None
    )


def test_repeated_hold_and_rapid_replacement_are_separate_delivery_problems():
    first = {
        "epoch": 1, "lap": 9, "t": 400, "revision": 1, "stops": HARD,
        "reason": "initial", "served": False,
    }
    second = dict(
        first, revision=2, t=2000, reason="neutral_pit", stops=[{"lap": 9, "tyre": "S"}]
    )
    row = dict(
        run(), errors=[], commits=[first, second],
        alerts=[[800, ["u/1", 9, "Stay out."]], [1600, ["u/2", 9, "Stay out."]]],
        radioLinks=[[800, "u/1", 9, 1], [1600, "u/2", 9, 1]],
    )
    failures = []
    integrity.check_delivery(row, failures, Counter())
    assert failures == [["r", 1600, "repeated hold", 1, 9]]
    row.update(alerts=[], radioLinks=[])
    assert not integrity.verify({"r": row}, {})["issues"]
    strict = integrity.verify({"r": row}, {}, fail_on_rapid=True)
    assert strict["rapid"] == [["r", 9, 1600, "initial", "neutral_pit"]]
    assert strict["issues"] == [["rapid plan changes need review", 1]]
    second.update(epoch=2)
    assert not integrity.verify({"r": row}, {}, fail_on_rapid=True)["issues"]


def test_refuse_mixed_or_unblinded_or_differently_seeded_metrics():
    r = dict(
        run(),
        manifest="hash",
        durationMs=801,
        ticks=4,
        model="frozen",
        protocol="blind-400ms-v1",
        excludedSeeds=4,
        kind=15,
    )
    batch = {"r": r}
    assert scores.protocols(batch, batch) == "blind-400ms-v1"
    for change in (
        {"protocol": "archive-control-v1"},
        {"excludedSeeds": 3},
        {"ticks": 3},
        {"errors": ["failed"]},
        {"finalEpoch": 3},
        {"manifest": "different"},
    ):
        with pytest.raises(ValueError):
            scores.protocols({"r": dict(r, **change)}, batch)
        with pytest.raises(ValueError):
            scores.protocols(batch, {"r": dict(r, **change)})
        assert (
            integrity.paired({"r": dict(r, **change)}, batch)["status"] == "not_scored"
        )
        with pytest.raises(ValueError):
            scores.paired({"r": dict(r, **change)}, batch)


def test_truncation_guard_checks_predictions_even_if_outcome_is_missing():
    r = dict(
        run(sample()),
        protocol="blind-400ms-v1",
        model="fixed",
        excludedSeeds=4,
        ticks=4,
        commits=[],
        alerts=[],
        radioLinks=[],
        errors=[],
        rivalForecasts=2,
        mfdRequests=[{"t": 2000}],
        rivalDigests=[[1200, 2, "abc"], [2500, 1, "def"]],
    )
    cut = dict(r, official=None, mfdRequests=[], rivalDigests=[[1200, 2, "abc"]])
    assert prefix.compare(r, cut, 1200)["rivalPrices"] == 2
    with pytest.raises(ValueError, match="rivalDigests"):
        prefix.compare(r, dict(cut, rivalDigests=[[1200, 2, "different"]]), 1200)
    with pytest.raises(ValueError, match="lapStats"):
        prefix.compare(r, dict(cut, lapStats=[sample(rank=1)]), 1200)
    with pytest.raises(ValueError, match="Ineligible"):
        prefix.compare(r, r, 1200)


@pytest.mark.parametrize(("year", "shift"), [(2025, 1), (2026, 0)])
def test_live_udp_records_a_single_call_then_scores_the_driven_schedule(
    year, shift, tmp_path, monkeypatch
):
    """Exercise the actual monitor without a dashboard, wheel, game input or audio."""
    monkeypatch.setenv("F125_UDP_PORT", "0")
    monkeypatch.setenv("F125_UDP_HOST", "127.0.0.1")
    monkeypatch.setenv("F125_GAME_STRATEGY_MODE", "mfd")
    monkeypatch.delenv("F125_HANDOFF_RECORDING", raising=False)
    monkeypatch.setattr(server, "WheelInput", lambda: Mock(poll=lambda: ()))
    monkeypatch.setattr(server, "StrategyRadio", Mock())
    monkeypatch.setattr(server.RacePitSync, "start", lambda self: None)
    root = tmp_path / "recordings"
    lock = future.freeze(root, tmp_path / "lock.json")
    with TestClient(server.app), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
        st = server.app.state
        address = ("127.0.0.1", st.udp.port)

        def send(data):
            tx.sendto(data, address)

        def prices():
            with closing(sqlite3.connect(st.advisor.path)) as db:
                return [
                    json.loads(r[0])
                    for r in db.execute(
                        "SELECT detail FROM strategy_trace WHERE kind='forecast'"
                    )
                ]

        deadline = monotonic() + 6
        frame = 10
        while monotonic() < deadline:
            w = packets(year, uid=40123, frame=frame)
            w[1][32] = 16
            struct.pack_into("<II", w[1], 670, 91, 92)
            sets = bytearray(231)
            sets[:29] = w[1][:29]
            sets[6] = 12
            sets[29] = 1
            for i, (code, life) in enumerate([(17, 6), (18, 15), (16, 8), (17, 10)]):
                struct.pack_into(
                    "<BBBBBBBhB",
                    sets,
                    30 + 10 * i,
                    code,
                    code,
                    5,
                    1,
                    15,
                    life,
                    15,
                    100,
                    i == 0,
                )
            for packet in [w[1], w[4], w[7], w[6], w[11], sets, w[0], w[2]]:
                send(packet)
            sleep(0.08)
            frame += 1
            if prices():
                break
        [saved] = prices()
        assert (
            saved["origin"] == "live"
            and saved["lap"] == 7
            and saved["rank"]
            and "finishError" not in saved
        )
        assert saved["model"] == lock["model"]
        [stop] = saved["strategy"]
        assert stop["tyre"] == "H"
        # Give the real 400 ms monitor another sample before changing laps.
        sleep(0.55)
        assert prices() == [saved]
        me = 29 + 57
        at = stop["lap"] + shift
        pit = packets(year, uid=40123, frame=frame)[2]
        pit[me + 33 : me + 36] = bytes([at, 2, 1])
        pit[me + 46] = 1
        send(pit)
        sleep(0.06)
        end = packets(year, uid=40123, frame=frame + 1)
        end[2][me + 33 : me + 36] = bytes([16, 0, 1])
        end[2][me + 45] = 3
        end[11][29:33] = bytes((1, 16, 2, 6))
        end[11][1436:1442] = bytes((at - 1, 17, 17, 255, 18, 18))
        send(end[11])
        send(end[2])
        final = bytearray(1134 if year == 2026 else 1042)
        final[:29] = end[2][:29]
        final[6] = 8
        final[29] = 2
        final[76:78] = bytes((1, 16))
        final[81] = 3
        send(final)
        deadline = monotonic() + 4
        while monotonic() < deadline and "finalClassification" not in st.udp.snapshot():
            sleep(0.01)
        assert "finalClassification" in st.udp.snapshot()
    review = strategy_review.recording_review(root / saved["recording"])
    [call] = review["validation"]
    assert call["status"] == ("other_path" if shift else "observed")
    assert call["finishError"] == (None if shift else 1 - saved["rank"])
    result = future.score(root, lock, tmp_path / "held-out")
    assert result["recordings"] == {"logged": 1}
    assert result["status"] == {call["status"]: 1}
    assert result["maeByRace"]["rows"] == int(not shift)
    # There is an active lap-7 observation, then a discontinuous jump to
    # another lap inside the pits. Never grade the earlier quote there.
    assert result["rejoin"]["quotes"] > 0
    assert result["rejoin"]["routine"]["rows"] == 0
