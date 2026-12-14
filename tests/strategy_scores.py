"""Compare rival probabilities, support and actual finish paths on common 400 ms rows.

Usage: python tests/strategy_scores.py BASELINE_DIR TRIAL_DIR
The trial directory receives the report. No live inputs are read.
"""

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

import strategy_evaluation as evaluation


def read(path):
    runs = {}
    for p in sorted(path.glob("[0-9]*-*.json")):
        r = json.loads(p.read_bytes())
        if r["id"] != p.stem or r["id"] in runs:
            raise ValueError(f"Unexpected recording identity: {p}")
        runs[r["id"]] = r
    return runs


def observed_cases(rows):
    cases = {
        (k, r["epoch"], r["slot"], r["lap"], r["t"]): dict(
            r, track=rec["track"], uid=rec["uid"]
        )
        for k, rec in rows.items()
        for r in rec["rivals"]
    }
    if len(cases) != sum(len(r["rivals"]) for r in rows.values()):
        raise ValueError("Duplicate rival predictions")
    return cases


def average(values, decimals=5):
    values = list(values)
    return round(mean(values), decimals) if values else None


def pct(values):
    return average((100 * v for v in values), 2)


def event(r, n):
    return r["actual"] is not None and r["actual"] < r["lap"] + n


def summarize(rows):
    yes = [r for r in rows if r["actual"] is not None]
    finished = [r for r in rows if r["total"] is not None]
    none = [r for r in rows if r["actual"] is None]
    errors = [abs(r["at"] - r["actual"]) for r in yes if r["at"] is not None]
    ranges = [r for r in yes if r.get("range")]
    high = [r for r in rows if r["prob"][0] >= 70]
    return {
        "rows": len(rows),
        "tracks": len({r["track"] for r in rows}),
        "races": len({r["uid"] for r in rows}),
        "actualNext": len(yes),
        "calls": len(errors),
        "medianLapError": median(errors) if errors else None,
        "maeWhenCalled": average(errors),
        "withinOne": sum(e <= 1 for e in errors),
        "exactPct": pct(r["at"] == r["actual"] for r in yes),
        "withinOnePct": pct(
            r["at"] is not None and abs(r["actual"] - r["at"]) <= 1 for r in yes
        ),
        "rangePct": pct(
            bool(r.get("range")) and r["range"][0] <= r["actual"] <= r["range"][1]
            for r in yes
        ),
        "rangeWidth": average(r["range"][1] - r["range"][0] + 1 for r in ranges),
        "noFurther": len(none),
        "noFurtherHitPct": pct(r["at"] is None for r in none),
        "noFurtherBrier": average(
            (r["noMore"] / 100 - int(r["actual"] is None)) ** 2
            for r in rows
            if r.get("noMore") is not None
        ),
        "countKnown": len(finished),
        "countPct": pct(r["total"] == r["count"] for r in finished),
        "oneHitPct": pct(r["count"] == 1 for r in finished if r["total"] == 1),
        "twoHitPct": pct(r["count"] == 2 for r in finished if r["total"] == 2),
        "brier": [
            average((r["prob"][i] / 100 - event(r, n)) ** 2 for r in rows)
            for i, n in enumerate([1, 3, 5])
        ],
        "high": len(high),
        "highObservedPct": pct(event(r, 1) for r in high),
        "falseHighFinish": sum(r["actual"] is None for r in high),
    }


def group(k, r):
    # Deterministic by circuit, never by individual lap or driver.
    yield "all"
    yield "circuit%4=1" if r["track"] % 4 == 1 else "other circuits"
    yield f"track-{r['track']}"
    if r["near"]:
        yield "near"
    if r["safety"] == 1:
        yield "SC"
    if r["safety"] == 2:
        yield "VSC"
    if r["mismatch"]:
        yield "transition"
    if r["weather"] < 3 and not r["safety"] and not r["mismatch"]:
        yield "dry green"
    if r["tyre"] in (16, 17, 18) and not r["mismatch"]:
        stage = "later" if r.get("prior") else "first"
        yield f"{stage}-{r['tyre']}"
    if r["totalLaps"] <= 15:
        yield "short"
    if (r.get("trend") or {}).get("wearSamples", 0) >= 3:
        yield "wheel history"


def control(r):
    # A simple life-only timing estimate. This cannot know compound obligations.
    left = r.get("stockLife")
    n = r["lap"] + max(1, left) - 1 if left is not None else r["totalLaps"]
    return n if n < r["totalLaps"] else None


def paired(base, trial):
    if any("protocol" in r for batch in (base, trial) for r in batch.values()):
        protocols(base, trial)
    a, b = observed_cases(base), observed_cases(trial)
    keys = sorted(a.keys() & b.keys())
    groups = defaultdict(list)
    for k in keys:
        if any(
            a[k][v] != b[k][v]
            for v in ("actual", "total", "tyre", "near", "weather", "safety")
        ):
            raise ValueError(f"outcome or exposure differs: {k}")
        for label in group(k, b[k]):
            groups[label].append(k)
    metrics = {
        "baseOnly": len(a) - len(keys),
        "trialOnly": len(b) - len(keys),
        "rivalValidation": evaluation.rival_metrics(a, b),
        "groups": {},
    }
    calibration = []
    for label, cases in groups.items():
        rows = [b[k] for k in cases]
        simple = [
            r
            for r in rows
            if r["actual"] is not None and r.get("stockLife") is not None
        ]
        metrics["groups"][label] = {
            "base": summarize([a[k] for k in cases]),
            "trial": summarize(rows),
            "lifeOnly": {
                "n": len(simple),
                "withinOnePct": pct(
                    control(r) is not None and abs(control(r) - r["actual"]) <= 1
                    for r in simple
                ),
                "trialSamePct": pct(
                    r["at"] is not None and abs(r["at"] - r["actual"]) <= 1
                    for r in simple
                ),
            },
        }
        if label.startswith("track-"):
            continue
        for side, m in (("base", a), ("trial", b)):
            for i, horizon in enumerate([1, 3, 5]):
                for lo, hi in [
                    (0, 9),
                    (10, 29),
                    (30, 49),
                    (50, 69),
                    (70, 89),
                    (90, 100),
                ]:
                    bucket = [m[k] for k in cases if lo <= m[k]["prob"][i] <= hi]
                    if bucket:
                        calibration.append(
                            [
                                label,
                                side,
                                horizon,
                                lo,
                                hi,
                                len(bucket),
                                average(r["prob"][i] for r in bucket),
                                pct(event(r, horizon) for r in bucket),
                            ]
                        )

    def ranks(data):
        return {(k, r["lap"], r["t"]): r for k, v in data.items() for r in v["matched"]}

    before, after = ranks(base), ranks(trial)
    for k in before.keys() & after.keys():
        if any(before[k][f] != after[k][f] for f in ("actual", "stops")):
            raise ValueError(f"Different observed finish or stop path: {k}")
    for label, need in (("commonRanks", False), ("commonPrePit", True)):
        same = sorted(
            k for k in before.keys() & after.keys() if not need or before[k]["stops"]
        )
        metrics[label] = {
            "n": len(same),
            "mae": [
                average(abs(m[k]["rank"] - m[k]["actual"]) for k in same)
                for m in (before, after)
            ],
        }
    return metrics, calibration


def protocols(a, b):
    """Same raw stream is necessary but insufficient if prior filters differ."""
    if (
        not a
        or a.keys() != b.keys()
        or any(
            (a[k]["manifest"], a[k]["ticks"]) != (b[k]["manifest"], b[k]["ticks"])
            for k in a
        )
    ):
        raise ValueError("Replay libraries or time bases differ")
    if not any("protocol" in r for runs in (a, b) for r in runs.values()):
        return "legacy"
    for runs in (a, b):
        if len({r.get("model") for r in runs.values()}) != 1:
            raise ValueError("Multiple engines in a replay batch")
        if any(r.get("errors") for r in runs.values()):
            raise ValueError("Replay integrity errors")
        if len({r.get("protocol") for r in runs.values()}) != 1:
            raise ValueError("Mixed protocols")
        for r in runs.values():
            # The pre-validation runner needs an adapter which records excluded
            # priors and the actual branch history. Never grade parity controls.
            if (
                runs is a
                and "protocol" not in r
                and r.get("model")
                and "excludedSeeds" in r
            ):
                continue
            if (
                r.get("protocol") != "blind-400ms-v1"
                or not r.get("model")
                or r["ticks"] != (r["durationMs"] + 399) // 400 + 1
            ):
                raise ValueError("Missing or changed 400 ms validation protocol")
    for key in a:
        for name in (
            "excludedSeeds",
            "finalEpoch",
            "rewindLimits",
            "uid",
            "kind",
            "track",
        ):
            if name not in a[key] or name not in b[key] or a[key][name] != b[key][name]:
                raise ValueError(f"Different {name} at {key}")
    return (
        "blind-400ms-v1" if "protocol" in next(iter(a.values())) else "adapted-baseline"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("trial", type=Path)
    args = parser.parse_args()
    a, b = read(args.baseline), read(args.trial)
    source = protocols(a, b)
    metrics, rows = paired(a, b)
    label = "paired-" + args.baseline.name
    metrics["use"] = "development_replay_only"
    metrics["baselineInput"] = source
    if source != "legacy":
        reports = args.trial / label
        reports.mkdir(exist_ok=True)
        metrics["validation"] = evaluation.audit(a, b, reports)
        print("Session weighted", metrics["validation"]["ranks"]["maeByRace"])
        print("All decisions", metrics["validation"]["selected"])
    (args.trial / (label + ".json")).write_text(
        json.dumps(metrics, indent=2), encoding="utf8"
    )
    with (args.trial / (label + ".csv")).open(
        "w", encoding="utf-8-sig", newline=""
    ) as out:
        w = csv.writer(out)
        w.writerow(
            [
                "group",
                "version",
                "laps",
                "min_pct",
                "max_pct",
                "rows",
                "mean_pct",
                "actual_pct",
            ]
        )
        w.writerows(rows)
    print("Rivals", metrics["rivalValidation"]["timingWithinOnePctByRace"])
    print("Legacy final-epoch matched rows", metrics["commonRanks"])


if __name__ == "__main__":
    main()
