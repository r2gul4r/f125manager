"""Re-price fixed decisions with independent draw permutations. No change to live policy.

Only the original forecast goes back to the engine. For a shadow calculation
relabel all driver identifiers consistently, which changes the permutations
in expectation.rs. Check the clocks, observations and path set did not change.
The extra draws reduce numerical selection bias, not structural model bias.
"""

import argparse
import csv
import json
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from statistics import mean
from time import perf_counter_ns
from unittest.mock import patch

import strategy_replay as replay
from expected_rank_scores import movement
from strategy_evaluation import table

BATCHES = 8


def relabel(value, aliases):
    if isinstance(value, str):
        return aliases.get(value, value)
    if isinstance(value, dict):
        return {k: relabel(v, aliases) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return type(value)(relabel(v, aliases) for v in value)
    return value


def schedule(path):
    return " ".join(f"{n}{tyre}" for n, tyre in path) or "finish"


def prices(fc, previous):
    result = {}
    control = {}
    for row in [
        *fc.get("plans", []),
        *fc.get("searchOptions", []),
        *fc.get("weatherOptions", []),
        *fc.get("neutralOptions", []),
        fc.get("basePlan"),
    ]:
        if row and row.get("expectation"):
            key = schedule(row["stops"])
            control[key] = row["remainingMs"], row.get("scenarioRanks")
            result[key] = row["expectation"]["rank"]
    if previous is not None and fc.get("acceptedExpectation"):
        result[schedule(previous)] = fc["acceptedExpectation"]["rank"]
    return result, (
        control,
        fc.get("acceptedMs"),
        fc.get("rankBoundaries"),
        fc["rankModel"],
    )


def independent(original, args, kwargs, rows):
    ids = {r[0] for r in args[0]}
    if ids & set("SMHIW"):
        raise ValueError("Ambiguous driver and compound labels")
    reference, control = prices(original(*args, **kwargs), args[14])
    for pair in rows:
        for side in ("base", "trial"):
            if abs(reference[pair[side + "Plan"]] - float(pair[side])) > 1e-8:
                raise ValueError("Failed to reproduce original prices")
    estimates = []
    for n in range(BATCHES):
        aliases = {name: f"validation-{n}/{name}" for name in ids}
        shadow = original(*relabel(args, aliases), **relabel(kwargs, aliases))
        estimate, check = prices(shadow, args[14])
        if check != control or estimate.keys() != reference.keys():
            raise ValueError(
                "The permutation changed non-sampled model inputs or paths"
            )
        estimates.append(estimate)
    for row in rows:
        x = [v[row["basePlan"]] for v in estimates]
        y = [v[row["trialPlan"]] for v in estimates]
        row.update(
            originalGain=float(row["base"]) - float(row["trial"]),
            base=mean(x),
            trial=mean(y),
            resampledGain=mean(x) - mean(y),
            positiveBatches=sum(a > b for a, b in zip(x, y)),
            negativeBatches=sum(a < b for a, b in zip(x, y)),
        )


def check_file(request):
    name, rows, trial = request
    wanted = defaultdict(list)
    for row in rows:
        wanted[int(row["epoch"]), int(row["lap"]), int(row["t"])].append(row)
    original = replay.f125_core.race_forecast
    capture = replay.rank_book
    pending = None
    times = []

    def forecast(*args, **kwargs):
        nonlocal pending
        start = perf_counter_ns()
        result = original(*args, **kwargs)
        dt = (perf_counter_ns() - start) / 1e6
        if result.get("rankModel"):
            pending = args, kwargs
            times.append(dt)
        return result

    def record(frame, plan, raw, t):
        book = capture(frame, plan, raw, t)
        if book and (cases := wanted.pop((book["epoch"], book["lap"], t), None)):
            independent(original, *pending, cases)
        return book

    with (
        patch.object(replay.f125_core, "race_forecast", forecast),
        patch.object(replay, "rank_book", record),
    ):
        result = replay.replay(replay.audit.LIB / name / "manifest.json")
    prior = json.loads((trial / (name + ".json")).read_bytes())
    if (
        wanted
        or result["errors"]
        or any(
            prior[k] != json.loads(json.dumps(result[k]))
            for k in (
                "model",
                "manifest",
                "ticks",
                "commits",
                "rankBooks",
                "alerts",
                "mfdRequests",
            )
        )
    ):
        raise ValueError(f"Simulation or plan drift on {name}")
    return rows, times


def requests(trial):
    by_file = defaultdict(list)
    for label in ("policies", "calls"):
        with (trial / ("expected-" + label + ".csv")).open(encoding="utf-8-sig") as f:
            for d in csv.DictReader(f):
                if label == "policies":
                    if not d["estimatedGain"] or d["different"] != "True":
                        continue
                else:
                    if not all(
                        d[k] == "True" for k in ("active", "elective", "comparable")
                    ):
                        continue
                    d.update(
                        basePlan=d["previous"],
                        trialPlan=d["plan"],
                        base=d["holdRank"],
                        trial=d["attackRank"],
                    )
                fields = (
                    "id",
                    "uid",
                    "track",
                    "epoch",
                    "lap",
                    "t",
                    "basePlan",
                    "trialPlan",
                    "base",
                    "trial",
                )
                by_file[d["id"]].append(dict(group=label, **{k: d[k] for k in fields}))
    return [(name, rows, trial) for name, rows in by_file.items()]


def run(trial, workers):
    jobs = requests(trial)
    rows, costs = [], []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for i, (estimates, dt) in enumerate(pool.map(check_file, jobs), 1):
            rows.extend(estimates)
            costs.extend(dt)
            print(i, len(jobs), len(rows), flush=True)
    costs.sort()
    summary = {
        "use": "simulation_only",
        "permutations": BATCHES,
        "replayedFiles": len(jobs),
        "workers": workers,
        "rustForecastMs": {
            "samples": len(costs),
            "p50": costs[len(costs) // 2],
            "p95": costs[int(len(costs) * 0.95)],
            "max": max(costs),
        },
    }
    for label in ("policies", "calls"):
        group = [r for r in rows if r["group"] == label]
        summary[label] = {
            "reweighted": movement(group, "base", "trial"),
            "wins": sum(r["resampledGain"] > 1e-8 for r in group),
            "losses": sum(r["resampledGain"] < -1e-8 for r in group),
            "worseThanHoldEveryBatch": sum(
                r["negativeBatches"] == BATCHES for r in group
            ),
        }
    table(trial / "resampled.csv", rows)
    (trial / "resampled.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    options = parser.parse_args()
    run(options.trial, options.workers)
