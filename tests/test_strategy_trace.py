import json
import sqlite3
from contextlib import closing
from queue import Queue

import pytest
from strategy_replay import ReplayPitSync
from test_strategy_conditions import setup_case
from test_strategy_journal import raw
from test_strategy_radio import directed

import server
import strategy_trace
from demo_strategy import Plan
from race_strategy import RacePlanStore, gp_key
from strategy_calls import apply_strategy
from strategy_review import review
from voice import strategy_radio


def test_observations_stay_with_revision_and_branch(tmp_path):
    s = RacePlanStore(tmp_path)
    snapshot = raw()
    gp = gp_key(snapshot, False)
    session = "87/1"
    s.commit(gp, session, Plan("M", ((13, "H"),)), decision=(7, 40000, "A"))
    f = {
        "planRevision": s.revision,
        "session": session,
        "lap": 8,
        "strategyClock": 1000,
        "strategyTick": 9400,
        "automaticStrategy": True,
        "holdReason": "inside_error",
        "decisionComparison": {"gainMs": 200, "thresholdMs": 400},
    }
    state = {"revision": s.revision, "phase": "confirmed", "target": "H", "attempts": 1}
    s.trace.observe(f, state)
    s.trace.observe(f, state)
    s.trace.radio(strategy_trace.context(f), "played", "Box next lap for hard tyres.")
    s.trace.observe({**f, "strategyTick": 9600, "lap": 9}, {**state, "phase": "fitted"})
    s.trace.observe(
        {**f, "strategyTick": 9610, "lap": 9},
        {**state, "revision": s.revision + 1, "phase": "failed"},
    )

    def history():
        with closing(sqlite3.connect(s.path)) as db:
            return strategy_trace.read(db, gp, "87")[s.revision]

    assert [e["kind"] for e in history()] == [
        "mfd",
        "assessment",
        "radio",
        "mfd",
        "assessment",
    ]
    s.rewind(raw(2, 9500), {"lap": 8, "currentMs": 1500}, 9500)
    # A late audio completion must not resurrect a discarded future event.
    s.trace.radio(
        strategy_trace.context({**f, "strategyTick": 9600, "lap": 9}), "played", "Old"
    )
    assert [e["kind"] for e in history()] == ["mfd", "assessment", "radio"]
    assert history()[1]["detail"]["thresholdMs"] == 400
    assert history()[2]["detail"]["status"] == "played"
    with closing(sqlite3.connect(s.path)) as db:
        assert db.execute("SELECT count(*) FROM strategy_trace").fetchone()[0] == 5
    s.trace.radio(strategy_trace.context({**f, "session": "87/2"}), "played", "New")
    assert history()[-1]["detail"]["message"] == "New"


@pytest.mark.parametrize(
    "kind,at,message",
    [
        ("cover", 10, "Box this lap for hard tyres."),
        ("overcut", 11, "Box next lap for hard tyres."),
    ],
)
def test_pit_trigger_commit_queue_radio_and_archive_share_revision(
    tmp_path, monkeypatch, kind, at, message
):
    s = RacePlanStore(tmp_path)
    snapshot = raw(2)
    snapshot.update(ageMs=0)
    me = snapshot["cars"][0]
    me.update(
        lap=10, currentMs=10000, stints=[(255, 17)], pitStops=0, pit=False, result=2
    )
    gp = gp_key(snapshot, False)
    f, plan = setup_case(kind)
    session = "87/2"
    s.commit(gp, session, plan, decision=(8, 1000, "A"))
    previous = s.revision
    monkeypatch.setattr(server.app.state, "advisor", s, raising=False)
    f.update(
        isRace=True,
        mode="race",
        canPlan=True,
        session=session,
        plan=plan.wire(),
        planRevision=previous,
        activeDirection="A",
        acceptedStops=plan.wire()["stops"],
    )
    f["cars"][1].update(pit=True)
    apply_strategy(f, plan)
    sync = ReplayPitSync()
    assert not strategy_radio.race_call(f)
    assert server.apply_direction_update(snapshot, f, sync=sync)
    assert not server.apply_direction_update(snapshot, f, sync=sync)
    current, label = s.selection(gp, session, 10, 10000)
    assert current.stops == ((at, "H"),)
    assert s.revision > previous
    assert sync.status(snapshot)["revision"] == s.revision
    assert sync.status(snapshot)["target"] == "H"
    published = directed(
        10,
        label,
        current.stops,
        planRevision=s.revision,
        automaticStrategy=True,
        session=session,
        strategyClock=10000,
        strategyTick=9000,
    )
    s.trace.observe(published, sync.status(snapshot))
    speech = strategy_radio.race_call(published).message()
    assert speech[2].endswith(message)
    s.trace.radio(strategy_trace.context(published), "simulated", speech[2])
    with closing(sqlite3.connect(s.path)) as db:
        changes = db.execute(
            "SELECT lap,clock,label,plan,rowid FROM plan_decisions ORDER BY rowid"
        ).fetchall()
        trace = strategy_trace.read(db, gp, "87")
    stored = review(snapshot, changes, trace)["changes"][-1]
    assert stored["revision"] == s.revision and stored["replaces"] == previous
    assert stored["reason"] == kind and stored["condition"]["observed"]
    assert stored["comparison"]["change"]
    assert [e["kind"] for e in stored["events"]] == ["mfd", "radio"]
    assert stored["finishError"] is None and not stored["matched"]


@pytest.mark.parametrize("level,status", [(0, "muted"), (30, "played")])
def test_radio_event_tracks_what_survived_debounce(
    tmp_path, monkeypatch, level, status
):
    logged = Queue()
    played = []
    monkeypatch.setattr(strategy_radio.volume, "levels", lambda path: {"voice": level})
    monkeypatch.setattr(strategy_radio, "RADIO_DEBOUNCE_MS", 150)
    radio = strategy_radio.StrategyRadio(tmp_path)
    radio.trace = type(
        "TestSink", (), {"radio": lambda self, *info: logged.put(info)}
    )()
    monkeypatch.setattr(radio, "_clip", lambda line: line)
    monkeypatch.setattr(radio, "_play", lambda line, gain: played.append(line))
    try:
        radio.observe(directed(14, planRevision=9, automaticStrategy=True))
        radio.observe(
            directed(14, stops=((15, "S"),), planRevision=10, automaticStrategy=True)
        )
        info, delivered, line = logged.get(timeout=4)
        assert (
            info[0] == 10
            and delivered == status
            and line.endswith("Box next lap for soft tyres.")
        )
        assert played == ([line] if level else [])
    finally:
        radio.close()


def test_legacy_review_no_trace_and_no_speculative_actual(tmp_path):
    with closing(sqlite3.connect(tmp_path / "legacy.db")) as db:
        assert strategy_trace.read(db, "x", "87") == {}
    snap = raw()
    snap["finalClassification"] = {
        "slot": 0,
        "position": 4,
        "status": 3,
        "laps": 30,
        "penaltySeconds": 0,
    }
    snap["cars"][0].update(position=4, fuelKg=0.8, finishFuelKg=1.1)
    basis = {
        "automatic": True,
        "changeReason": "overcut",
        "metrics": {"central": 2},
        "priorServices": 0,
        "replaces": 3,
        "estimatedFuelAtFinish": 1.5,
        "currentFuelKg": 19.5,
        "fuelProjection": {"burnKg": 18},
    }

    def report(when):
        data = {
            "start": "M",
            "stops": [{"tyre": "H", "lap": when}],
            "strategyEvidence": basis,
        }
        return review(
            snap,
            [(10, 100, "C", json.dumps(data), 4)],
            {4: [{"kind": "radio", "detail": {"status": "muted"}}]},
        )["changes"][0]

    r = report(12)
    assert (
        r["revision"] == 4 and r["replaces"] == 3 and r["events"][0]["kind"] == "radio"
    )
    assert (
        r["actualNext"] == {"lap": 13, "tyre": "H"}
        and not r["matched"]
        and r["finishError"] is None
    )
    assert r["observedBurnKg"] == 18.4 and r["fuelErrorKg"] == -0.4
    assert report(13)["finishError"] == 2
    snap["cars"][0].pop("finishFuelKg")
    assert report(13)["fuelErrorKg"] is None
