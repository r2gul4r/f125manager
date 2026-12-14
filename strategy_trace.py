"""Optional, revision-scoped evidence for post-race analysis."""

import json
import logging
import sqlite3
from contextlib import closing

import rejoin_shadow
import strategy_validation


def upgrade(db):
    rejoin_shadow.upgrade(db)
    db.execute("""CREATE TABLE IF NOT EXISTS strategy_trace(
        revision INTEGER NOT NULL,
        session TEXT NOT NULL, lap INTEGER NOT NULL, clock INTEGER, tick INTEGER,
        kind TEXT NOT NULL, detail TEXT NOT NULL, superseded TEXT
    )""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS trace_revision ON strategy_trace(revision, superseded)"
    )


def rewind(db, gp, uid, session, lap, clock, target):
    # A surviving plan can have observations on *both* sides of the rewind.
    # Branch events by their own ticks, independently from their decision.
    db.execute(
        """UPDATE strategy_trace SET superseded=? WHERE superseded IS NULL
                 AND revision IN (SELECT rowid FROM plan_decisions WHERE gp=? AND uid=?)
                 AND CASE WHEN tick IS NOT NULL AND ? IS NOT NULL THEN tick>?
                     ELSE (lap,clock)>(?,?) END""",
        (session, gp, uid, target, target, lap, clock),
    )


def read(db, gp, uid):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='strategy_trace'"
    ).fetchone():
        return {}
    result = {}
    for revision, lap, clock, kind, detail in db.execute(
        """SELECT s.revision,s.lap,s.clock,s.kind,s.detail
        FROM strategy_trace s JOIN plan_decisions d ON d.rowid=s.revision
        WHERE d.gp=? AND d.uid=? AND s.superseded IS NULL AND d.superseded IS NULL ORDER BY s.rowid""",
        (gp, uid),
    ):
        result.setdefault(revision, []).append(
            {"lap": lap, "clock": clock, "kind": kind, "detail": json.loads(detail)}
        )
    return result


def context(frame):
    return (
        frame.get("planRevision"),
        frame.get("session"),
        frame.get("lap"),
        frame.get("strategyClock"),
        frame.get("strategyTick"),
    )


def audit_evidence(frame):
    comparison = frame.get("decisionComparison") or {}
    return {
        "reason": frame.get("holdReason"),
        "flag": frame.get("flag"),
        "accepted": frame.get("acceptedStops"),
        "candidate": comparison.get("attackStops"),
        "gainMs": comparison.get("gainMs"),
        "thresholdMs": comparison.get("thresholdMs"),
        "holdRanks": comparison.get("holdRanks"),
        "attackRanks": comparison.get("attackRanks"),
        "condition": frame.get("conditionalPit"),
        "shadow": frame.get("shadow"),
        "weather": (frame.get("weatherReview") or {}).get("reason"),
        "late": bool(frame.get("entryDeferred")),
        **{
            k: comparison[k]
            for k in ("delayRisk", "delayOptions", "exposedOptions", "withoutDelay",
                      "rivalResponses", "responseRejected", "expected", "rankModel")
            if k in comparison
        },
        **(
            {"neutralResponseCheck": frame["neutralResponseCheck"]}
            if frame.get("neutralResponseCheck")
            else {}
        ),
        **(
            {"neutralDelayCheck": frame["neutralDelayCheck"]}
            if frame.get("neutralDelayCheck")
            else {}
        ),
    }


class Recorder:
    def __init__(self, path):
        self.path = path
        self.rejoin = rejoin_shadow.Observer(path)
        self.seen = {}
        self.branch = None
        self.active_branch = None

    def append(self, info, kind, details):
        revision, session, lap, _, _ = info
        if not revision or not session or not lap:
            return False
        try:
            with closing(sqlite3.connect(self.path, timeout=0.15)) as db, db:
                # Radio completion runs on another thread. Either the insert
                # precedes the rewind transaction (which will archive it), or
                # the new epoch is active and the old event is obsolete.
                db.execute("BEGIN IMMEDIATE")
                active = self.active_branch
                if (
                    active
                    and active != session
                    and active.partition("/")[0] == session.partition("/")[0]
                ):
                    return False
                # On reconnect the cache is empty. Keep the first pre-outcome
                # prediction for this revision/lap even if its price changed.
                if (
                    kind == "forecast"
                    and db.execute(
                        """SELECT 1 FROM strategy_trace WHERE revision=? AND lap=?
                       AND kind='forecast' AND superseded IS NULL LIMIT 1""",
                        (revision, lap),
                    ).fetchone()
                ):
                    return True
                written = db.execute(
                    """INSERT INTO strategy_trace(revision,session,lap,clock,tick,kind,detail)
                    SELECT ?,?,?,?,?,?,? WHERE EXISTS(
                    SELECT 1 FROM plan_decisions WHERE rowid=? AND uid=? AND superseded IS NULL)""",
                    (
                        *info,
                        kind,
                        json.dumps(details, separators=(",", ":")),
                        revision,
                        session.split("/")[0],
                    ),
                )
            return bool(written.rowcount)
        except (sqlite3.Error, ValueError, TypeError) as exc:
            logging.getLogger(__name__).warning("Strategy trace skipped: %s", exc)
            return False

    def observe(self, frame, state=None, *, raw=None, origin="live", elapsed=None):
        if not frame or not frame.get("automaticStrategy") or frame.get("paused"):
            return
        if raw is not None:
            self.rejoin.observe(raw, frame, origin, elapsed)
        info = context(frame)
        revision, session, lap, _, _ = info
        if not revision or frame.get("autoUpdate") or frame.get("stintCheckpoint"):
            return
        if self.branch != (session, revision):
            self.branch = (session, revision)
            self.seen.clear()
        if raw and self.seen.get("forecast") != lap:
            try:
                frozen = strategy_validation.prediction(frame, raw, origin, elapsed)
                if frozen and self.append(info, "forecast", frozen):
                    self.seen["forecast"] = lap
            except (OSError, KeyError, TypeError, ValueError) as exc:
                logging.getLogger(__name__).warning(
                    "Forecast evidence skipped: %s", exc
                )
        if state and state.get("revision") == revision:
            status = {
                k: state.get(k) for k in ("phase", "attempts", "target", "fitted")
            }
            if self.seen.get("mfd") != status and self.append(info, "mfd", status):
                self.seen["mfd"] = status
        if (
            frame.get("holdReason")
            or frame.get("decisionComparison")
            or frame.get("conditionalPit")
            or frame.get("weatherReview")
            or frame.get("neutralDelayCheck")
        ):
            detail = audit_evidence(frame)
            c = detail["condition"] or {}
            key = (
                lap,
                detail["reason"],
                detail["flag"],
                c.get("target"),
                c.get("state"),
                detail["weather"],
                detail["late"],
            )
            # The monitor samples frequently. Keep the first complete price
            # for each distinct decision state, not each changed millisecond.
            if self.seen.get("lap") != lap:
                self.seen["lap"] = lap
                self.seen["checks"] = set()
            if key not in self.seen["checks"] and self.append(
                info, "assessment", detail
            ):
                self.seen["checks"].add(key)

    def radio(self, info, status, message):
        if info:
            self.append(info, "radio", {"status": status, "message": message})
