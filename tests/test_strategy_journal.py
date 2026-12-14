import sqlite3
from contextlib import closing

import pytest

import strategy_journal
from demo_strategy import Plan
from race_strategy import RacePlanStore, gp_key


def raw(epoch=1, tick=9000):
    return {
        "uid": 87,
        "format": 2026,
        "track": 2,
        "sessionType": 15,
        "strategyRules": [13, 79],
        "seasonLink": 21,
        "weekendLink": 12,
        "sessionLength": 6,
        "length": 5000,
        "totalLaps": 30,
        "epoch": epoch,
        "timingFrame": tick,
        "player": 0,
        "cars": [
            {
                "slot": x,
                "lap": 30,
                "result": 3,
                "pitStops": 1,
                "stints": [(12, 17), (255, 18)],
                "currentMs": 40000,
            }
            for x in range(4)
        ],
    }


def test_clock_backstep_never_erases_decision(tmp_path):
    s = RacePlanStore(tmp_path)
    gp = gp_key(raw(), False)
    old = Plan("M", ((18, "H"),))
    s.commit(gp, "87/1", old, decision=(8, 40000, "A"))
    for clock in [40000, 39999, 39968, 40002]:
        assert s.selection(gp, "87/1", 8, clock) == (old, "A")
    assert s.restore_decision(gp, "87/1", 7, 0) == (None, None)
    assert RacePlanStore(tmp_path).selection(gp, "87/1", 9, 0) == (old, "A")


def test_rewind_preserves_old_log_and_rejects_late_packet(tmp_path):
    s = RacePlanStore(tmp_path)
    gp = gp_key(raw(), False)
    car = {"lap": 8, "currentMs": 40000}
    old = Plan("M", ((18, "H"),))
    assert s.timeline.accept(s, raw(), car)
    s.commit(gp, "87/1", old, decision=(8, 40000, "A"))
    assert s.timeline.accept(s, raw(tick=12000), car)
    s.commit(gp, "87/1", Plan("M", ((16, "H"),)), decision=(9, 1500, "B"))
    assert not s.timeline.accept(s, raw(tick=11999), car)
    new = {**raw(epoch=3, tick=13000), "rewindLimits": [(1, 11000), (2, 12600)]}
    assert s.timeline.accept(s, new, car)
    assert not s.timeline.accept(s, raw(tick=13010), car)
    assert s.selection(gp, "87/3", 10, 0) == (old, "A")
    assert RacePlanStore(tmp_path).selection(gp, "87/3", 10, 0) == (old, "A")
    with closing(sqlite3.connect(s.path)) as db:
        assert db.execute(
            "SELECT label,superseded FROM plan_decisions ORDER BY rowid"
        ).fetchall() == [("A", None), ("B", "87/3")]


def test_old_schema_remains_readable_after_upgrade(tmp_path):
    with closing(sqlite3.connect(tmp_path / "gp-strategy.sqlite3")) as db, db:
        db.execute("CREATE TABLE plan_decisions(gp,uid,lap,clock,label,plan)")
        db.execute(
            "INSERT INTO plan_decisions VALUES('live/1','42',1,200,'A',?)",
            ('{"start":"M","stops":[]}',),
        )
        assert strategy_journal.active(db) == "1"
    s = RacePlanStore(tmp_path)
    assert s.restore_decision("live/1", "42/1", 2, 0)[1] == "A"
    assert RacePlanStore(tmp_path).selection("live/1", "42/1", 3, 0)[1] == "A"


def test_terminal_with_identical_display_and_late_history(tmp_path):
    store = RacePlanStore(tmp_path)
    final = raw()
    f = {
        "session": "87/1",
        "lap": 30,
        "flag": "TRACK CLEAR",
        "player": 0,
        "sessionName": "Race",
        "totalLaps": 30,
        "cars": [{"bestMs": 93000, "tyre": "H", "position": 5}],
    }
    store.observe({**final, "cars": [{**c, "result": 2} for c in final["cars"]]}, f)
    late = {**final, "cars": final["cars"][:3]}
    store.observe(late, {**f, "raceFinished": True})
    p = tmp_path / "rival-patterns" / "87.json"
    assert not p.exists()
    store.observe_finish({**final, "paused": True})
    stamp = p.read_bytes()
    store.observe_finish(final)
    RacePlanStore(tmp_path).observe_finish(final)
    assert p.read_bytes() == stamp


@pytest.mark.parametrize("flag", ["handoff", "spectating"])
def test_viewers_never_write_pattern(tmp_path, flag):
    RacePlanStore(tmp_path).observe_finish({**raw(), flag: True})
    assert not (tmp_path / "rival-patterns").exists()
