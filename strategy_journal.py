"""Append-only decision history, with an active timeline per race UID."""

import sqlite3
from contextlib import closing

import strategy_trace


def upgrade(db):
    # Old recordings opened read-only by the review UI need no migration.
    strategy_trace.upgrade(db)
    fields = {row[1] for row in db.execute("PRAGMA table_info(plan_decisions)")}
    for field, kind in (
        ("session", "TEXT"),
        ("tick", "INTEGER"),
        ("superseded", "TEXT"),
    ):
        if field not in fields:
            db.execute(f"ALTER TABLE plan_decisions ADD COLUMN {field} {kind}")
    db.execute(
        "CREATE INDEX IF NOT EXISTS active_decisions ON plan_decisions(gp,uid,superseded,lap,clock)"
    )


def active(db):
    """Use only on databases opened before the writer has run upgrade()."""
    return (
        "superseded IS NULL"
        if any(
            r[1] == "superseded"
            for r in db.execute("PRAGMA table_info(plan_decisions)")
        )
        else "1"
    )


def branch(path, gp, session, lap, clock, target):
    """Keep the old plan for auditing but exclude it from all future selections."""
    uid = session.split("/")[0]
    with closing(sqlite3.connect(path)) as db, db:
        strategy_trace.rewind(db, gp, uid, session, lap, clock, target)
        db.execute(
            """UPDATE plan_decisions SET superseded=? WHERE gp=? AND uid=?
               AND superseded IS NULL AND CASE
               WHEN tick IS NOT NULL AND ? IS NOT NULL THEN tick>?
               ELSE (lap,clock)>(?,?) END""",
            (session, gp, uid, target, target, lap, clock),
        )


class Timeline:
    def __init__(self):
        self.latest = None

    def accept(self, store, raw, car):
        uid, epoch = raw["uid"], raw["epoch"]
        tick = raw.get("timingFrame")
        current = (uid, epoch, tick)
        previous = self.latest
        if previous and uid == previous[0]:
            if epoch < previous[1]:
                return False
            if epoch == previous[1]:
                if tick is not None and previous[2] is not None and tick < previous[2]:
                    return False
            elif car["lap"] > 0:
                # A single poll can cross more than one rewind. No decision
                # beyond the earliest surviving frame can be resurrected.
                limits = raw.get("rewindLimits") or ()
                targets = [n for _, n in limits[-(epoch - previous[1]) :]]
                store.rewind(raw, car, min(targets) if targets else tick)
            else:
                # The first complete lap packet establishes the rewind target.
                return False
        self.latest = current
        return True
