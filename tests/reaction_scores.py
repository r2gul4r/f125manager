"""Match schedules before actual entries. Path coverage is not causal accuracy."""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import rejoin_scores
import strategy_evaluation as ev

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from strategy_review import final_snapshot
from strategy_validation import rival_outcome


def grade(lap, actor, car):
    slot, gap, paths, prior, tyre = actor
    if (
        len(paths) != 6
        or abs(gap) > 6000
        or any(n is not None and n <= lap for n in paths)
    ):
        raise ValueError("Invalid conditional response")
    result = (
        rival_outcome({"lap": lap, "prior": prior, "tyre": tyre}, car) if car else None
    )
    row = {"slot": slot, "gapMs": gap, "paths": paths, "width": len(set(paths))}
    if not result:
        return dict(row, status="unconfirmed")
    n = result["actual"]
    if n == lap:
        return dict(row, actual=n, status="same_lap")
    return dict(
        row,
        actual=n,
        status="scored",
        exact=n == paths[0],
        covered=n in paths,
        action="finish" if n is None else "cover" if n == lap + 1 else "later",
    )


def metrics(rows):
    scored = [r for r in rows if r["status"] == "scored"]
    return {
        "status": dict(Counter(r["status"] for r in rows)),
        "n": len(scored),
        "visits": len({(r["id"], r["entryMs"]) for r in scored}),
        "sessions": len({r["uid"] for r in scored}),
        "actions": dict(Counter(r["action"] for r in scored)),
        "width": dict(Counter(r["width"] for r in scored)),
        "exact": sum(r["exact"] for r in scored),
        "covered": sum(r["covered"] for r in scored),
        "coveredByAction": dict(Counter(r["action"] for r in scored if r["covered"])),
        "missDirection": dict(
            Counter(
                "predicted_finish"
                if r["paths"][0] is None
                else "actual_finish"
                if r["actual"] is None
                else "later"
                if r["actual"] > r["paths"][0]
                else "earlier"
                for r in scored
                if not r["covered"]
            )
        ),
    }


def report(runs, root, out, *, outcomes=None):
    out.mkdir(parents=True, exist_ok=True)
    rows, decisions, interventions = [], [], []
    counts = Counter()
    for run in runs:
        for row in run.get("reactionReviews", []):
            if ev.branch_status(row, run) not in ("retained", "final"):
                counts["rewound"] += 1
                continue
            key = {"id": run["id"], "track": run["track"], "uid": run["uid"]}
            decisions.append({**key, **row})
            for case in [row["case"], *row["rejected"], row["neutral"]]:
                if not case:
                    continue
                counts["pairedChecks"] += 1
                counts["swingChanges"] += int(len(set(case["places"])) > 1)
                counts["rankChanges"] += int(
                    any(len(set(case[k])) > 1 for k in ("holdRanks", "attackRanks"))
                )
                counts["trafficChanges"] += int(
                    any(
                        any(case[k])
                        for k in ("attackTrafficDeltaMs", "holdTrafficDeltaMs")
                    )
                )
            if row["rejected"] or row["neutral"]:
                interventions.append(decisions[-1])
        if not (run.get("review") or {}).get("pits"):
            continue
        prices = {(p["epoch"], p["tick"]): p for p in run["rejoinShadow"]}
        cars = None
        for v in rejoin_scores.visits(run):
            if v["status"] != "scored":
                continue
            q = prices[v["epoch"], v["tick"]]
            actors = q.get("reactionNow", [])
            if not actors:
                continue
            if cars is None:
                if outcomes is None:
                    path = root / run["id"]
                    raw = final_snapshot(
                        path, (path / "manifest.json").stat().st_mtime_ns
                    )
                else:
                    raw = outcomes[run["id"]]
                    if raw["manifest"] != run["manifest"]:
                        raise ValueError("Outcomes from another recording")
                cars = {c["slot"]: c for c in raw["cars"]}
            if len({a[0] for a in actors}) != len(actors):
                raise ValueError("Duplicate rival in quote")
            for actor in actors:
                rows.append(
                    {
                        **{
                            k: v[k]
                            for k in (
                                "id",
                                "track",
                                "uid",
                                "lap",
                                "entryMs",
                                "ageMs",
                                "horizonMs",
                                "epoch",
                                "tick",
                            )
                        },
                        "prior": actor[3],
                        "tyre": actor[4],
                        **grade(v["lap"], actor, cars.get(actor[0])),
                    }
                )
    result = {
        "reviews": len(decisions),
        "interventions": len(interventions),
        "vetoedPaths": sum(len(r["rejected"]) for r in interventions),
        "neutral": sum(bool(r["neutral"]) for r in interventions),
        **counts,
        "horizons": {
            str(h): metrics([r for r in rows if r["horizonMs"] == h])
            for h in rejoin_scores.HORIZONS
        },
    }
    ev.table(out / "actors.csv", rows)
    ev.table(out / "reviews.csv", decisions)
    ev.table(out / "interventions.csv", interventions)
    (out / "summary.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def matched(base, trial, summary, changes, *, extension_only=False):
    import strategy_scores

    files = sorted(p.name for p in base.glob("[0-9]*-*.json"))
    if not files or files != sorted(p.name for p in trial.glob("[0-9]*-*.json")):
        raise ValueError("Mismatched recording library")
    for name in files:
        a, b = (json.loads((d / name).read_bytes()) for d in (base, trial))
        key = Path(name).stem
        if strategy_scores.protocols({key: a}, {key: b}) != "blind-400ms-v1":
            raise ValueError("Requires a blind 400ms replay")
        for col in (
            "id",
            "uid",
            "manifest",
            "ticks",
            "durationMs",
            "excludedSeeds",
            "official",
            "rewindLimits",
            "finalEpoch",
            "rivalDigests",
            "laneUpdates",
            "outcome",
        ):
            if a[col] != b[col]:
                raise ValueError(f"Changed {col} in {key}")
        for label, r in (("base", a), ("trial", b)):
            if summary.setdefault(label, r["model"]) != r["model"] or r["errors"]:
                raise ValueError("Mixed versions or replay failures")
        if a["id"] != key or b["ticks"] != (b["durationMs"] + 399) // 400 + 1:
            raise ValueError("Invalid file name or cadence")
        for p, q in zip(a["rejoinShadow"], b["rejoinShadow"], strict=True):
            if extension_only:
                for old, new in zip(
                    p.get("reactionNow", ()), q.get("reactionNow", ()), strict=True
                ):
                    if (
                        old[:2] != new[:2]
                        or old[3:] != new[3:]
                        or old[2][:4] != new[2][:4]
                        or old[2][5:] != new[2][5:]
                    ):
                        raise ValueError(
                            "Opponent or non-extension path changed in " + key
                        )
                    if new[2][4] != new[2][0] and (
                        new[2][4] is None
                        or new[2][4] <= max(q["lap"] + 1, new[2][0] or 0)
                    ):
                        raise ValueError("Extension is not delayed")
                p = {k: v for k, v in p.items() if k != "reactionNow"}
            if p != {k: v for k, v in q.items() if k != "reactionNow"}:
                raise ValueError("Changed prior rejoin quote in " + key)
            summary["pairedQuotes"] += 1
        for col in ("mfdRequests", "alerts", "radioLinks"):
            summary[col + "ChangedFiles"] += int(a[col] != b[col])

        def calls(r):
            return [
                {
                    k: c[k]
                    for k in ("t", "lap", "epoch", "reason", "served", "stops", "was")
                }
                for c in r["commits"]
            ]

        if calls(a) != calls(b):
            changes.append(
                {"id": key, "track": b["track"], "base": calls(a), "trial": calls(b)}
            )
        summary["files"] += 1
        yield b


def main():
    import delay_scores
    import exit_scores

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("trial", type=Path)
    args = parser.parse_args()
    meta = {
        "use": "development",
        "files": 0,
        "pairedQuotes": 0,
        "alertsChangedFiles": 0,
        "radioLinksChangedFiles": 0,
        "mfdRequestsChangedFiles": 0,
    }
    changes = []
    runs = list(matched(args.baseline, args.trial, meta, changes))
    out = args.trial / "rejoin"
    out.mkdir(exist_ok=True)
    meta["changedCallsFiles"] = len(changes)
    (out / "calls.json").write_text(json.dumps(changes, indent=2), encoding="utf-8")
    root = ROOT / "data/recordings"
    print(meta, flush=True)
    print(report(runs, root, out / "reaction"), flush=True)
    rejoin_scores.report(runs, out, meta)
    delay_scores.report(runs, root, out / "delay", meta)
    exit_scores.report(runs, root, out / "exit", meta)


if __name__ == "__main__":
    main()
