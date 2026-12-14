"""Freeze today's library and score only later, pre-recorded live calls.

python tests/strategy_future.py freeze output/validation/frozen.json
python tests/strategy_future.py score output/validation/frozen.json output/validation/future
"""

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from statistics import mean
from time import time_ns

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import delay_scores
import exit_scores
import reaction_scores
import rejoin_outcomes
import rejoin_scores
import rival_entry_scores
import rival_lane
import strategy_evaluation
import udp_scan

from strategy_review import recording_review
from strategy_validation import model_id

RACES = {15, 16, 17, 19, 20}


def scorer_id():
    """Bind the evaluation rules separately from the live application version."""
    digest = sha256()
    for filename in (
        __file__,
        strategy_evaluation.__file__,
        delay_scores.__file__,
        exit_scores.__file__,
        reaction_scores.__file__,
        rejoin_outcomes.__file__,
        rejoin_scores.__file__,
        rival_entry_scores.__file__,
        rival_lane.__file__,
        udp_scan.__file__,
    ):
        digest.update(sha256(Path(filename).read_bytes()).digest())
    return digest.hexdigest()


def library(root):
    records = []
    for path in sorted(root.glob("*/manifest.json")):
        m = json.loads(path.read_bytes())
        if path.parent.name != m["id"]:
            raise ValueError(f"Recording id mismatch {path}")
        records.append((path.parent, m))
    return records


def meetings(root):
    path = root / "gp-strategy.sqlite3"
    by_uid = defaultdict(set)
    if path.is_file():
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            for uid, gp in db.execute("SELECT uid, gp FROM sessions"):
                by_uid[str(uid)].add(gp)
    return by_uid


def freeze(root, dest):
    # All already inspected data is development data, including incomplete
    # recordings. A later file for the same session/GP is not a new race.
    records = library(root)
    groups = meetings(root)
    uids = set(groups) | {str(m["uid"]) for _, m in records}
    lock = {
        "protocol": "prospective-v1",
        "model": model_id(),
        "scorer": scorer_id(),
        "cutoffMs": time_ns() // 1_000_000,
        "knownUids": sorted(uids),
        "knownMeetings": sorted({gp for gps in groups.values() for gp in gps}),
        "files": len(records),
    }
    dest.parent.mkdir(exist_ok=True, parents=True)
    with dest.open("x", encoding="utf8") as out:
        json.dump(lock, out, indent=2)
    return lock


def eligible(lock, m, gps):
    if str(m["uid"]) in lock["knownUids"]:
        return "known_session"
    if m["startedMs"] <= lock["cutoffMs"]:
        return "before_freeze"
    if (
        not gps
        or len(gps) != 1
        or any("/session/" in gp or gp.startswith("replay/") for gp in gps)
    ):
        return "unverified_meeting"
    if gps.intersection(lock["knownMeetings"]):
        return "known_meeting"
    return None


def live_prices(lock, m, review):
    checks = (review or {}).get("validation", [])
    if not checks:
        return [], "no_live_log"
    if any(c["origin"] != "live" for c in checks):
        return [], "replay"
    if any(c["model"] != lock["model"] for c in checks):
        return [], "different_model"
    if any(
        c.get("t") is None
        or not 0 <= c["t"] <= m["durationMs"]
        or not m["startedMs"]
        <= (c.get("issuedMs") or 0)
        <= m["startedMs"] + m["durationMs"]
        for c in checks
    ):
        return [], "invalid_time"

    # Live snapshot time can be older than publication time. Only forecasts
    # published before a verified entry qualify as pre-stop forecasts.
    def check_entry(c):
        if c.get("status") != "observed" or not c.get("strategy"):
            return c
        next_lap = c["strategy"][0]["lap"]
        entries = [
            p.get("entryMs") for p in review.get("pits", []) if p["lap"] == next_lap
        ]
        if len(entries) != 1 or entries[0] is None:
            return dict(c, status="unverified_entry", finishError=None, pitGroup=None)
        if max(c["t"], c["issuedMs"] - m["startedMs"]) >= entries[0]:
            return dict(c, status="late", finishError=None, pitGroup=None)
        return c

    return [check_entry(c) for c in checks], None


def race_mean(rows, field):
    by_uid = strategy_evaluation.group_by(
        [r for r in rows if r.get(field) is not None], "uid"
    )
    return {
        "sessions": len(by_uid),
        "rows": sum(map(len, by_uid.values())),
        "value": round(mean(mean(v[field] for v in g) for g in by_uid.values()), 5)
        if by_uid
        else None,
    }


def expected_error(check):
    """Only compare to an observed finish on this exact originally quoted path."""
    expected = check.get("expectedRank")
    if (check.get("status") != "observed" or check.get("finishError") is None
            or expected is None or not 1 - 1e-8 <= expected <= 24 + 1e-8):
        return None
    actual = check["rank"] + check["finishError"]
    return abs(actual - expected)


def rival_metrics(uid, r):
    """Score next service at once. Score total stops only on confirmed finishes."""
    actual, total = r["actual"], r.get("total")
    at, count = r["at"], r.get("count")
    probabilities = r.get("prob") or ()
    known = total is not None and count is not None
    return {
        "uid": uid,
        "slot": r["slot"],
        "lap": r["lap"],
        "at": at,
        "actual": actual,
        "count": count,
        "total": total,
        "countProb": r.get("countProb"),
        "countHitPct": 100 * int(total == count) if known else None,
        "countLoss": strategy_evaluation.count_loss(r)
        if total is not None and r.get("countProb")
        else None,
        "hitPct": 100 * int(at is not None and abs(at - actual) <= 1)
        if actual is not None
        else None,
        **{
            f"brier{width}": (
                probabilities[i] / 100
                - int(actual is not None and actual < r["lap"] + width)
            )
            ** 2
            if i < len(probabilities)
            else None
            for i, width in enumerate((1, 3, 5))
        },
    }


def score(root, lock, dest):
    if lock.get("protocol") != "prospective-v1" or not lock.get("model"):
        raise ValueError("Unknown validation lock")
    if lock.get("scorer") != scorer_id() or lock["model"] != model_id():
        raise ValueError("Use the frozen model and scoring rules for this test")
    register = []
    events = []
    rivals = []
    groups = meetings(root)
    first = set()
    first_rival = set()
    missing_rival_model = 0
    pending = []
    rejected = set()
    for path, m in sorted(library(root), key=lambda p: (p[1]["startedMs"], p[0])):
        if m.get("sessionType") not in RACES:
            continue
        uid = str(m["uid"])
        skipped = eligible(lock, m, groups.get(uid))
        checks = []
        if not skipped:
            checks, skipped = live_prices(lock, m, recording_review(path))
        pending.append((path, m, checks, skipped))
        if skipped:
            rejected.add(uid)
    # A reconnect can create multiple files for one UID. Do not keep just the
    # favourable segment if another part was unlogged or changed engines.
    for path, m, checks, skipped in pending:
        uid = str(m["uid"])
        if not skipped and uid in rejected:
            skipped = "ineligible_session_part"
            checks = []
        register.append(
            {
                "id": path.name,
                "uid": uid,
                "track": m.get("track"),
                "status": skipped or "logged",
                "forecasts": len(checks),
            }
        )
        for c in sorted(checks, key=lambda p: p["t"]):
            key = uid, c["lap"]
            error = c["finishError"]
            events.append(
                {
                    "id": path.name,
                    "uid": uid,
                    "track": m.get("track"),
                    "lap": c["lap"],
                    "t": c["t"],
                    "issuedMs": c["issuedMs"],
                    "revision": c["revision"],
                    "first": key not in first,
                    "schedule": strategy_evaluation.schedule(c["strategy"]),
                    "forecast": c["rank"],
                    "expectedRank": c.get("expectedRank"),
                    "absExpectedError": expected_error(c),
                    "status": c["status"],
                    "pitGroup": c["pitGroup"],
                    "absError": abs(error)
                    if c["status"] == "observed" and error is not None
                    else None,
                }
            )
            first.add(key)
            for r in c["rivals"]:
                rk = uid, r["slot"], r["lap"]
                if rk in first_rival:
                    continue
                first_rival.add(rk)
                # Without the driver model Rust emits a generic five-scenario
                # window on the player's clock. Do not score it as a per-car
                # prediction, or cherry-pick a later quote for this lap.
                if not r.get("countProb"):
                    missing_rival_model += 1
                    continue
                rivals.append(rival_metrics(uid, r))
    sampled = [c for c in events if c["first"]]
    shared = [c for c in sampled if c["absExpectedError"] is not None]
    result = {
        "protocol": lock["protocol"],
        "model": lock["model"],
        "scorer": lock["scorer"],
        "cutoffMs": lock["cutoffMs"],
        "recordings": dict(Counter(r["status"] for r in register)),
        "allRevisions": len(events),
        "sampledLaps": len(sampled),
        "status": dict(Counter(e["status"] for e in sampled)),
        "maeByRace": race_mean(sampled, "absError"),
        "samePathExpectedRankMAE": {
            "central": race_mean(shared, "absError"),
            "expected": race_mean(shared, "absExpectedError"),
        },
        "maeByClass": {
            k: race_mean(g, "absError")
            for k, g in strategy_evaluation.group_by(sampled, "pitGroup").items()
            if k
        },
        "rivalMissingModel": missing_rival_model,
        "rivalTimingWithinOnePct": race_mean(rivals, "hitPct"),
        **{f"rivalBrier{n}": race_mean(rivals, f"brier{n}") for n in (1, 3, 5)},
        "rivalCountHitPct": race_mean(rivals, "countHitPct"),
        "rivalCountLoss": race_mean(rivals, "countLoss"),
        "rivalCountByActual": {
            str(n): race_mean([r for r in rivals if r["total"] == n], "countHitPct")
            for n in (0, 1, 2)
        },
    }
    dest.mkdir(exist_ok=False, parents=True)
    result["rejoin"] = rejoin_scores.prospective(root, lock, dest / "rejoin", register)
    for name, rows in (("register", register), ("calls", events), ("rivals", rivals)):
        strategy_evaluation.table(dest / (name + ".csv"), rows)
    (dest / "summary.json").write_text(json.dumps(result, indent=2), encoding="utf8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT / "data/recordings")
    command = parser.add_subparsers(dest="mode", required=True)
    command.add_parser("freeze").add_argument("lock", type=Path)
    run = command.add_parser("score")
    run.add_argument("lock", type=Path)
    run.add_argument("out", type=Path)
    args = parser.parse_args()
    if args.mode == "freeze":
        lock = freeze(args.root, args.lock)
        print(
            "Frozen",
            lock["files"],
            "files",
            len(lock["knownUids"]),
            "sessions",
            lock["model"],
        )
    else:
        print(score(args.root, json.loads(args.lock.read_bytes()), args.out))


if __name__ == "__main__":
    main()
