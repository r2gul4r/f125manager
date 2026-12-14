"""Validation by race. Predictions are paired before checking which path was driven."""

import csv
import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from strategy_validation import path_status, pit_group


def group_by(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return groups


def aggregate(rows, key="uid", higher=False, interval=False):
    """One vote per independent group, even if its recording has many laps."""
    grouped = group_by(rows, key)
    pairs = [
        (mean(x["base"] for x in group), mean(x["trial"] for x in group))
        for group in grouped.values()
    ]
    deltas = [b - a for a, b in pairs]
    wins = sum((d > 0 if higher else d < 0) for d in deltas)
    tied = deltas.count(0)
    bounds = None
    if interval and len(pairs) > 1:
        rng = random.Random(54321)
        samples = sorted(
            sum(rng.choices(deltas, k=len(pairs))) / len(pairs) for _ in range(10000)
        )
        bounds = [round(samples[i], 5) for i in (250, 9750)]
    return {
        "rows": len(rows),
        "groups": len(grouped),
        "base": round(mean(a for a, _ in pairs), 5) if pairs else None,
        "trial": round(mean(b for _, b in pairs), 5) if pairs else None,
        "better": wins,
        "worse": len(pairs) - wins - tied,
        "same": tied,
        "pairedDelta95": bounds,
    }


def count_loss(row):
    """Multiclass Brier. Normalize integer display rounding. Include unseen outcomes."""
    probs = dict(row["countProb"])
    total = sum(probs.values())
    if (
        row["total"] is None
        or total <= 0
        or not all(isinstance(n, int) and n >= 0 for n in probs)
        or len(probs) != len(row["countProb"])
        or any(not 0 <= p <= 100 for p in probs.values())
        or abs(total - 100) > len(probs) * 0.5
    ):
        raise ValueError("Invalid count observation or probability mass")
    return sum(
        (probs.get(k, 0) / total - (k == row["total"])) ** 2
        for k in probs.keys() | {row["total"]}
    )


def rival_metrics(a, b):
    timing, risk, count = [], [], []
    for key in sorted(a.keys() & b.keys()):
        left, right = a[key], b[key]
        if any(left[k] != right[k] for k in ("actual", "total", "uid", "track")):
            raise ValueError(f"Different outcomes or sessions at {key}")
        shared = {"uid": right["uid"], "track": right["track"]}
        target = right["actual"]
        if target is not None:

            def hit(r):
                return 100 * int(
                    r["at"] is not None and abs(r["at"] - r["actual"]) <= 1
                )

            timing.append(
                dict(
                    shared,
                    base=hit(left),
                    trial=hit(right),
                    stop=(right["slot"], target),
                )
            )
        if right["total"] is not None:
            count.append(
                dict(
                    shared,
                    base=100 * (left["count"] == left["total"]),
                    trial=100 * (right["count"] == right["total"]),
                )
            )
        observed = int(target is not None and target < right["lap"] + 3)
        risk.append(
            dict(
                shared,
                base=(left["prob"][1] / 100 - observed) ** 2,
                trial=(right["prob"][1] / 100 - observed) ** 2,
            )
        )
    return {
        "timingWithinOnePctByRace": aggregate(timing, higher=True, interval=True),
        "timingWithinOnePctByTrack": aggregate(timing, "track", higher=True),
        "uniqueSubsequentStops": len({(v["uid"], v["stop"]) for v in timing}),
        "totalStopsHitPctByRace": aggregate(count, higher=True),
        "brier3ByRace": aggregate(risk, interval=True),
        "scoredIncludingNoStop": len(risk),
    }


def schedule(stops):
    return (
        (" ".join(f"{s['lap']}{s['tyre']}" for s in stops) or "finish")
        if stops is not None
        else None
    )


def branch_status(row, run, paired_tick=None):
    epoch = row["epoch"]
    last = run.get("finalEpoch")
    if epoch == last:
        return "final"
    limits = run.get("rewindLimits", [])
    tick = row.get("tick")
    if tick is None:
        tick = paired_tick
    if tick is None or not last or not 1 <= epoch < last or len(limits) != last - 1:
        return "unverified_branch"
    return (
        "rewound"
        if any(tick > target for _, target in limits[epoch - 1 :])
        else "retained"
    )


def label(row, run, tick, visits):
    if not row:
        return "missing"
    branch = branch_status(row, run, tick)
    if branch not in ("final", "retained"):
        return branch
    status = path_status(row, run["outcome"])
    if status == "observed" and any(
        p["lap"] == s["lap"]
        and p.get("entryMs") is not None
        and row["t"] >= p["entryMs"]
        for p in visits
        for s in row["strategy"]
    ):
        return "late"
    return status


def entries(run):
    cases = {(r["t"], r["epoch"], r["lap"]): r for r in run["lapStats"]}
    if len(cases) != len(run["lapStats"]):
        raise ValueError("Duplicate sampled price " + run["id"])
    return cases


def eligible(row):
    return bool(
        row
        and row["held"]
        and row["auto"]
        and row["available"]
        and row["rank"]
        and row["strategy"] is not None
    )


def prices(base, trial):
    """Outer join. Retain even superseded, unavailable and unmatched forecasts."""
    seen = set()
    for rid, right in sorted(trial.items(), key=lambda p: (p[1]["startedMs"], p[0])):
        left = base[rid]
        if (
            left["uid"] != right["uid"]
            or left["track"] != right["track"]
            or left["official"] != right["official"]
            or ("outcome" in left and left["outcome"] != right["outcome"])
        ):
            raise ValueError("Outcome mismatch " + rid)
        a, b = entries(left), entries(right)
        result = right["outcome"]
        visits = (right.get("review") or {}).get("pits", [])
        for t, epoch, lap in sorted(a.keys() | b.keys()):
            x, y = a.get((t, epoch, lap)), b.get((t, epoch, lap))
            # Older runs may have no frame counter. A tick is recoverable only
            # at the very same raw stream, epoch, lap and elapsed millisecond.
            tick = (y or {}).get("tick")
            if (
                x
                and y
                and (
                    x.get("tick", tick) != tick
                    or x["fitted"] != y["fitted"]
                    or x["pos"] != y["pos"]
                )
            ):
                raise ValueError(f"Different telemetry at {rid} {t}")
            common = eligible(x) and eligible(y)
            row = {
                "id": rid,
                "uid": right["uid"],
                "track": right["track"],
                "epoch": epoch,
                "lap": lap,
                "t": t,
                "tick": tick,
                "branch": branch_status(y or x, right, tick),
                "pairedPrice": common,
                "different": x["strategy"] != y["strategy"] if common else None,
                "officialFinish": (result or {}).get("rank"),
            }
            for name, item in (("base", x), ("trial", y)):
                status = label(item, right, tick, visits)
                row[name + "Status"] = status
                row[name + "Plan"] = schedule((item or {}).get("strategy"))
                row[name + "Rank"] = (item or {}).get("rank")
                row[name + "Error"] = (
                    abs(item["rank"] - result["rank"]) if status == "observed" else None
                )
            paired = row["baseError"] is not None and row["trialError"] is not None
            if paired and row["different"]:
                raise ValueError("Two incompatible schedules earned a factual result")
            key = right["uid"], lap
            # Decide eligibility before looking at the outcome. Never select
            # the best fitting repeated prediction from a later branch or file.
            first = (
                common and row["branch"] in ("final", "retained") and key not in seen
            )
            if first:
                seen.add(key)
            row["firstPair"] = first
            row["scoredPair"] = paired and first
            observed = (
                x
                if row["baseStatus"] == "observed"
                else y
                if row["trialStatus"] == "observed"
                else None
            )
            row["pitGroup"] = (
                pit_group(observed["strategy"], visits) if observed else None
            )
            row["nextLap"] = (
                observed["strategy"][0]["lap"]
                if observed and observed["strategy"]
                else None
            )
            yield row


def decisions(run):
    """Revision-level holds vs actual calls, including changes within a lap."""
    review = run.get("review") or {}
    active = {c["revision"]: c for c in review.get("changes", [])}
    for c in run["commits"]:
        if c["served"]:
            continue
        accepted = active.get(c["revision"])

        # Rewind pruning is performed by the decision journal. Never count
        # a cancelled call just because its schedule recurs on a later branch.
        def score(path, rank, c=c, accepted=accepted):
            if not accepted:
                return "not_in_final_journal", None
            if path is None:
                return "missing", None
            sample = {
                "lap": c["lap"],
                "strategy": path,
                "rank": rank,
                "held": True,
                "auto": True,
                "available": True,
                "fitted": c["tyre"],
                "visits": c.get("visits"),
            }
            state = path_status(sample, run["outcome"])
            if state == "observed" and any(
                p["lap"] == s["lap"]
                and p.get("entryMs") is not None
                and c["t"] >= p["entryMs"]
                for p in review["pits"]
                for s in path
            ):
                state = "late"
            return state, abs(
                rank - run["outcome"]["rank"]
            ) if state == "observed" else None

        previous = c["was"] if c["reason"] != "initial" else None
        hold = c["hold"] if previous is not None else None
        chosen = c["after"]
        old_status, old_error = score(previous, hold)
        new_status, new_error = score(c["stops"], chosen)
        if old_error is not None and new_error is not None and previous != c["stops"]:
            raise ValueError("Counterfactual was scored as observed")
        yield {
            "id": run["id"],
            "uid": run["uid"],
            "track": run["track"],
            "epoch": c["epoch"],
            "revision": c["revision"],
            "t": c["t"],
            "lap": c["lap"],
            "reason": c["reason"],
            "active": bool(accepted),
            "hold": schedule(previous),
            "plan": schedule(c["stops"]),
            "holdEstimate": hold,
            "planEstimate": chosen,
            "simulatedPlaces": hold - chosen if hold and chosen else None,
            "holdStatus": old_status,
            "planStatus": new_status,
            "holdError": old_error,
            "planError": new_error,
            "pitGroup": pit_group(c["stops"], review["pits"])
            if new_status == "observed"
            else None,
        }


def rank_metrics(cases):
    pairs = [
        {**x, "base": x["baseError"], "trial": x["trialError"]}
        for x in cases
        if x["scoredPair"]
    ]
    pending = [r for r in pairs if r["nextLap"] is not None]
    last = {}
    for r in pending:
        key = r["uid"], r["nextLap"]
        if key not in last or last[key]["lap"] < r["lap"]:
            last[key] = r
    per_stop = list(last.values())
    joint = [r for r in cases if r["firstPair"]]
    return {
        "samples": len(cases),
        "firstPairedPrices": len(joint),
        "pairedSessions": len({r["uid"] for r in joint}),
        "differentSchedules": sum(r["different"] for r in joint),
        "differentSessions": len({r["uid"] for r in joint if r["different"]}),
        "differentPaths": dict(
            Counter(
                f"{r['baseStatus']}/{r['trialStatus']}" for r in joint if r["different"]
            )
        ),
        "differentWithObservedBase": sum(
            r["different"] and r["baseStatus"] == "observed" for r in joint
        ),
        "differentWithObservedTrial": sum(
            r["different"] and r["trialStatus"] == "observed" for r in joint
        ),
        "branches": dict(Counter(r["branch"] for r in cases)),
        "baseStatus": dict(Counter(r["baseStatus"] for r in cases)),
        "trialStatus": dict(Counter(r["trialStatus"] for r in cases)),
        "maeByRace": aggregate(pairs, interval=True),
        "maeByTrack": aggregate(pairs, "track"),
        "noMoreStops": aggregate([r for r in pairs if r["nextLap"] is None]),
        "prePit": aggregate(pending),
        "lastForecastPerStop": aggregate(per_stop),
        "prePitByClass": {
            key: aggregate(values)
            for key, values in group_by(pending, "pitGroup").items()
        },
        "lastByClass": {
            key: aggregate(values)
            for key, values in group_by(per_stop, "pitGroup").items()
        },
    }


def table(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        if rows:
            writer = csv.DictWriter(
                f, fieldnames=list(dict.fromkeys(k for row in rows for k in row))
            )
            writer.writeheader()
            for row in rows:
                writer.writerow(
                    {
                        k: json.dumps(v) if isinstance(v, (list, dict)) else v
                        for k, v in row.items()
                    }
                )


def visit_scores(visits):
    """A fresh rejoin estimate is not an old dashboard estimate or a finish forecast."""

    def errors(rows, forecast, actual):
        by_uid = defaultdict(list)
        for p in rows:
            if p.get(forecast) is not None and p.get(actual) is not None:
                by_uid[p["uid"]].append(abs(p[forecast] - p[actual]))
        return {
            "stops": sum(map(len, by_uid.values())),
            "sessions": len(by_uid),
            "maeByRace": round(mean(mean(x) for x in by_uid.values()), 5)
            if by_uid
            else None,
        }

    return {
        name: {
            "stops": len(group),
            "rejoinPositions": errors(group, "recalculated", "observed"),
            "netLossMs": errors(group, "predictedMs", "measuredMs")
            if name
            in ("routine", "long_service", "extended_wait", "long_service_and_wait")
            else None,
        }
        for name, group in group_by(visits, "class").items()
    }


def audit(base, trial, out):
    cases = list(prices(base, trial))
    calls = [c for run in trial.values() for c in decisions(run)]
    visits = [
        dict(id=r["id"], uid=r["uid"], track=r["track"], **p)
        for r in trial.values()
        for p in (r.get("review") or {}).get("pits", [])
    ]
    table(out / "validation-paths.csv", cases)
    table(out / "validation-decisions.csv", calls)
    table(out / "validation-visits.csv", visits)
    table(
        out / "validation-races.csv",
        [
            {
                "uid": uid,
                "track": group[0]["track"],
                "differentPlans": sum(r["firstPair"] and r["different"] for r in group),
                "pairedRows": sum(r["scoredPair"] for r in group),
                "pairedPrePit": sum(
                    r["scoredPair"] and r["nextLap"] is not None for r in group
                ),
                **{
                    side + "Mae": mean(errors)
                    if (errors := [r[side + "Error"] for r in group if r["scoredPair"]])
                    else None
                    for side in ("base", "trial")
                },
            }
            for uid, group in group_by(cases, "uid").items()
        ],
    )
    return {
        "use": "development_replay_only",
        "cannotMeasureCausalGain": True,
        "ranks": rank_metrics(cases),
        "decisions": len(calls),
        "selected": dict(Counter(c["planStatus"] for c in calls)),
        "prior": dict(Counter(c["holdStatus"] for c in calls)),
        "visits": dict(Counter(v["class"] for v in visits)),
        "exitChecks": visit_scores(visits),
        "excludedSeeds": sum(r["excludedSeeds"] for r in trial.values()),
    }
