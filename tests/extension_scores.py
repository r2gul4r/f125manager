"""Paired extension audit. Outcome extraction is separate from the decision process."""

import argparse
import csv
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

import reaction_scores
import strategy_evaluation as ev

from strategy_review import final_snapshot


def outcomes(base, out):
    """Only for grading. Extract final records after running the baseline."""
    rows = {}
    for path in sorted(base.glob("[0-9]*-*.json")):
        run = json.loads(path.read_bytes())
        if not (run.get("review") or {}).get("pits"):
            continue
        source = reaction_scores.ROOT / "data/recordings" / run["id"]
        manifest = source / "manifest.json"
        if sha256(manifest.read_bytes()).hexdigest() != run["manifest"]:
            raise ValueError("Recording changed")
        raw = final_snapshot(source, manifest.stat().st_mtime_ns)
        if str(raw["uid"]) != run["uid"] or raw["epoch"] != run["finalEpoch"]:
            raise ValueError("Wrong session or branch")
        rows[run["id"]] = {
            "manifest": run["manifest"],
            "cars": [
                {
                    k: car.get(k)
                    for k in ("slot", "stints", "lap", "pitStops", "pit", "result")
                }
                for car in raw["cars"]
            ],
        }
        print(len(rows), run["id"], flush=True)
    out.write_text(json.dumps(rows), encoding="utf-8")


def actor_rows(directory):
    with (directory / "actors.csv").open(encoding="utf-8-sig", newline="") as f:
        table = {}
        for r in csv.DictReader(f):
            key = (r["id"], r["entryMs"], r["horizonMs"], r["slot"])
            if key in table:
                raise ValueError("Duplicate opponent at a visit")
            table[key] = r
        return table


def control(paths, lap):
    # Keep the same number of distinct guesses. This is a timing heuristic
    # for scoring only. It has no tyre, weather or stock feasibility filter.
    choices = set(paths[:4] + paths[5:])
    if paths[4] not in choices:
        choices.add(max((paths[0] or 0) + 1, lap + 2))
    if len(choices) != len(set(paths)):
        raise ValueError("Control width mismatch")
    return choices


def compare(old, new, out):
    a, b = actor_rows(old), actor_rows(new)
    if a.keys() != b.keys():
        raise ValueError("Different audiences")
    pairs = []
    for key, r in b.items():
        p = a[key]
        if any(
            r[k] != p[k]
            for k in (
                "status",
                "ageMs",
                "actual",
                "exact",
                "action",
                "gapMs",
                "lap",
                "uid",
            )
        ):
            raise ValueError("Changes outside scenario coverage")
        if r["status"] != "scored":
            continue
        before, after = json.loads(p["paths"]), json.loads(r["paths"])
        actual = int(r["actual"]) if r["actual"] else None
        naive = control(after, int(r["lap"]))
        pairs.append(
            {
                **{
                    k: r[k]
                    for k in ("id", "uid", "track", "lap", "slot", "entryMs", "action")
                },
                "horizonMs": int(r["horizonMs"]),
                "actual": actual,
                "normal": after[0],
                "oldExtend": before[4],
                "newExtend": after[4],
                "widthOld": len(set(before)),
                "widthNew": len(set(after)),
                "old": actual in before,
                "new": actual in after,
                "simple": actual in naive,
                "changed": after[4] != before[4],
            }
        )
    ev.table(out / "pairs.csv", pairs)
    summary = {}
    for horizon in (0, 5000, 10000):
        rows = [r for r in pairs if r["horizonMs"] == horizon]
        delta = Counter()
        for r in rows:
            delta[r["uid"]] += int(r["new"]) - int(r["old"])
        summary[horizon] = {
            "rows": len(rows),
            **{
                k: sum(r[k] for r in rows)
                for k in ("old", "new", "simple", "changed", "widthOld", "widthNew")
            },
            "added": sum(r["new"] and not r["old"] for r in rows),
            "lost": sum(r["old"] and not r["new"] for r in rows),
            "sessions": dict(
                Counter(
                    "gain" if v > 0 else "loss" if v < 0 else "same"
                    for v in delta.values()
                )
            ),
            "vsSimpleWins": sum(r["new"] and not r["simple"] for r in rows),
            "vsSimpleLosses": sum(r["simple"] and not r["new"] for r in rows),
        }
    return summary


def score(base, trial, truth):
    meta = {
        "use": "development",
        "files": 0,
        "pairedQuotes": 0,
        "alertsChangedFiles": 0,
        "radioLinksChangedFiles": 0,
        "mfdRequestsChangedFiles": 0,
    }
    changes = []
    outcomes_by_id = json.loads(truth.read_bytes())
    root = reaction_scores.ROOT / "data/recordings"
    for target in (base, trial):
        dest = target / "rejoin/reaction"
        runs = (
            (
                json.loads(path.read_bytes())
                for path in sorted(base.glob("[0-9]*-*.json"))
            )
            if target == base
            else reaction_scores.matched(
                base, trial, meta, changes, extension_only=True
            )
        )
        result = reaction_scores.report(runs, root, dest, outcomes=outcomes_by_id)
        print(target, result["reviews"], result["horizons"]["0"], flush=True)
    out = trial / "rejoin"
    meta["changedCallsFiles"] = len(changes)
    (out / "calls.json").write_text(json.dumps(changes, indent=2), encoding="utf8")
    meta["paired"] = compare(base / "rejoin/reaction", out / "reaction", out)
    (out / "extension.json").write_text(json.dumps(meta, indent=2), encoding="utf8")
    print(meta, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("truth", type=Path)
    parser.add_argument("--trial", type=Path)
    args = parser.parse_args()
    if args.trial:
        score(args.baseline, args.trial, args.truth)
    else:
        outcomes(args.baseline, args.truth)
