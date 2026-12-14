"""Paired box-now forecast scores. No strategy or future packets used to make a quote.

python tests/rejoin_scores.py BASELINE_DIR TRIAL_DIR
"""

import argparse
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import mean

import strategy_evaluation as ev

HORIZONS = (0, 5000, 10000)
MAX_AGE = 2000
EXAMPLES = (5, 11)  # Monaco and Monza were examined in development.


def check_quote(p):
    # A missing probability is a zero correction, never a missing baseline.
    base, mask = p["base"], p["mask"]
    prices = dict(p["prices"])
    mass = p["gainMass"]
    if not (
        1 <= base <= 24
        and 0 <= mask < (1 << 24)
        and 0 <= p["slot"] < 24
        and not mask & (1 << p["slot"])
        and mask.bit_count() < base
        and len(prices) == len(p["prices"]) == len(mass) - 1
        and all(
            0 <= slot < 24
            and mask & (1 << slot)
            and type(pct) is int
            and 0 <= pct <= 100
            for slot, pct in prices.items()
        )
        and all(0 <= m <= 1 for m in mass)
        and math.isclose(sum(mass), 1, abs_tol=2e-8)
        and math.isclose(base - sum(prices.values()) / 100, p["mean"], abs_tol=1e-6)
        and base - len(prices)
        <= p["range"][0]
        <= p["projected"]
        <= p["range"][1]
        <= base
    ):
        raise ValueError("Invalid rejoin distribution")
    # Independent integer arithmetic checks every stored mass, tie and bound.
    # Scores below still use the archived prediction, not a replacement.
    weights = [1]
    for pct in prices.values():
        weights = [
            a * (100 - pct) + b * pct
            for a, b in zip([*weights, 0], [0, *weights], strict=True)
        ]
    scale = 100 ** len(prices)
    if any(abs(w / scale - m) > 5.01e-10 for w, m in zip(weights, mass, strict=True)):
        raise ValueError("Invalid rejoin probability mass")

    def rank(q):
        cumulative = 0
        for gain, w in enumerate(weights):
            cumulative += w
            if cumulative * 10 >= scale * q:
                return base - gain
        raise ValueError("Empty distribution")

    if (p["projected"], *p["range"]) != (rank(5), rank(9), rank(1)):
        raise ValueError("Invalid rejoin rank or interval")


def ranked_score(base, mass, actual):
    """Sum squared CDF residuals over ranks. A deterministic forecast gives MAE."""
    return sum(
        (sum(mass[max(0, base - rank) :]) - int(actual <= rank)) ** 2
        for rank in range(1, 24)
    )


def prepare(run):
    seen = set()
    valid = []
    for p in run["rejoinShadow"]:
        key = p["epoch"], p["tick"]
        if key in seen:
            raise ValueError("Duplicate rejoin tick " + run["id"])
        seen.add(key)
        check_quote(p)
        if ev.branch_status(p, run) in ("final", "retained"):
            valid.append(p)
    return sorted(valid, key=lambda p: (p["t"], p["epoch"], p["tick"]))


def select(prices, entry, horizon):
    # Select by publication and telemetry clocks before looking at rank/stop class.
    deadline = min(entry - 1, entry - horizon)
    return next(
        (p for p in reversed(prices) if max(p["t"], p.get("issuedT", 0)) <= deadline),
        None,
    )


def visits(run):
    prices = prepare(run)
    entries = set()
    for stop in (run.get("review") or {}).get("pits", []):
        entry = stop.get("entryMs")
        if entry is not None and entry in entries:
            raise ValueError("Duplicate pit entry " + run["id"])
        entries.add(entry)
        for h in HORIZONS:
            p = select(prices, entry, h) if entry is not None else None
            actual = stop.get("observed")
            row = {
                "id": run["id"],
                "uid": run["uid"],
                "track": run["track"],
                "lap": stop["lap"],
                "horizonMs": h,
                "entryMs": entry,
                "exitMs": stop.get("exitMs"),
                "class": stop["class"],
                "safety": stop.get("safety"),
                "wet": stop.get("wet"),
                "actual": actual,
                "native": stop.get("recalculated"),
                "serviceMs": stop.get("serviceMs"),
                "measuredMs": stop.get("measuredMs"),
                "predictedMs": stop.get("predictedMs"),
                "ageMs": entry - h - p["t"] if p else None,
                "tick": p["tick"] if p else None,
                "epoch": p["epoch"] if p else None,
                "t": p["t"] if p else None,
                "issuedT": p.get("issuedT") if p else None,
            }
            if (
                entry is None
                or not (1 <= (actual or 0) <= 24)
                or (stop.get("exitMs") or 0) <= entry
                or stop["class"] == "incomplete"
            ):
                reason = "incomplete"
            elif p is None:
                reason = "no_pre_entry_quote"
            elif row["ageMs"] > MAX_AGE:
                reason = "stale"
            elif p["lap"] != stop["lap"]:
                reason = "different_lap"
            elif p["safety"] != stop.get("safety") or stop["class"] == "flag_change":
                reason = "flag_change"
            else:
                reason = "scored"
                base, trial = p["base"], p["projected"]
                row.update(
                    base=base,
                    trial=trial,
                    average=p["mean"],
                    absBase=abs(base - actual),
                    absTrial=abs(trial - actual),
                    delta=abs(trial - actual) - abs(base - actual),
                    rankedScore=round(ranked_score(base, p["gainMass"], actual), 9),
                    low=p["range"][0],
                    high=p["range"][1],
                    exposed=p["mask"].bit_count(),
                    covered=len(p["prices"]),
                    prices=p["prices"],
                    mass=p["gainMass"],
                    expectedGain=round(base - p["mean"], 6),
                    observedDelta=base - actual,
                    lossMs=p["lossMs"],
                )
            yield dict(row, status=reason)


def metrics(rows):
    sample = [r for r in rows if r["status"] == "scored"]
    errors = [
        {
            "uid": r["uid"],
            "track": r["track"],
            "base": r["absBase"],
            "trial": r["absTrial"],
        }
        for r in sample
    ]
    native = [
        {"uid": r["uid"], "base": abs(r["native"] - r["actual"]), "trial": r["absBase"]}
        for r in sample
        if r["native"] is not None
    ]

    def rate(n):
        return ev.aggregate(
            [
                {
                    "uid": r["uid"],
                    "base": 100 * (r["base"] <= n),
                    "trial": 100 * (r["trial"] <= n),
                }
                for r in errors
            ],
            higher=True,
        )

    def average(numbers):
        return round(mean(numbers), 5) if sample else None

    return {
        "visits": len(rows),
        "coverage": dict(Counter(r["status"] for r in rows)),
        "maeByRace": ev.aggregate(errors, interval=True),
        "maeByCircuit": ev.aggregate(errors, "track"),
        "nativeVs400ms": ev.aggregate(native),
        "exactPctByRace": rate(0),
        "withinOnePctByRace": rate(1),
        "rankedScoreByRace": ev.aggregate(
            [
                {"uid": r["uid"], "base": r["absBase"], "trial": r["rankedScore"]}
                for r in sample
            ],
            interval=True,
        ),
        "byVisit": {
            "better": sum(r["delta"] < 0 for r in sample),
            "worse": sum(r["delta"] > 0 for r in sample),
            "same": sum(r["delta"] == 0 for r in sample),
            "changed": sum(r["base"] != r["trial"] for r in sample),
            "baseTooOptimistic": sum(r["base"] < r["actual"] for r in sample),
            "trialTooOptimistic": sum(r["trial"] < r["actual"] for r in sample),
            "intervalHitPct": average(
                100 * (r["low"] <= r["actual"] <= r["high"]) for r in sample
            ),
            "intervalSpan": average(r["high"] - r["low"] for r in sample),
            "meanObservedDelta": average(r["observedDelta"] for r in sample),
            "meanPredictedGain": average(r["expectedGain"] for r in sample),
            "exposedCars": sum(r["exposed"] for r in sample),
            "pricedCars": sum(r["covered"] for r in sample),
        },
    }


def report(runs, out, provenance):
    rows = [r for run in runs for r in visits(run)]
    by_horizon = {}
    breakdown = []
    for h in HORIZONS:
        group = [r for r in rows if r["horizonMs"] == h]
        main = [r for r in group if r["class"] == "routine"]
        by_horizon[str(h)] = {
            "routine": metrics(main),
            "otherCircuitsRoutine": metrics(
                [r for r in main if r["track"] not in EXAMPLES]
            ),
            "all": metrics(group),
        }
        for key in ("class", "track", "wet", "safety"):
            for label, subset in ev.group_by(group, key).items():
                for cohort, parts in (
                    ("all", subset),
                    ("routine", [r for r in subset if r["class"] == "routine"]),
                ):
                    if not parts or key == "class" and cohort == "routine":
                        continue
                    sample = [r for r in parts if r["status"] == "scored"]
                    a = ev.aggregate(
                        [
                            {
                                "uid": r["uid"],
                                "base": r["absBase"],
                                "trial": r["absTrial"],
                            }
                            for r in sample
                        ]
                    )
                    breakdown.append(
                        dict(
                            horizonMs=h,
                            cohort=cohort,
                            by=key,
                            value=label,
                            visits=len(parts),
                            **a,
                        )
                    )

    result = dict(
        provenance,
        horizons=by_horizon,
        maxAgeMs=MAX_AGE,
        exampleTracks=list(EXAMPLES),
        totalQuotes=sum(len(r["rejoinShadow"]) for r in runs),
        disclaimer="Pit-exit errors on driven stops only. Neither finish gains nor causal effects.",
    )
    out.mkdir(parents=True, exist_ok=True)
    ev.table(out / "visits.csv", rows)
    ev.table(out / "breakdown.csv", breakdown)
    (out / "summary.json").write_text(json.dumps(result, indent=2), encoding="utf8")
    return result


def unchanged(run):
    # Compare all previous evidence, including branch outcomes, accepted plans,
    # rival digests, MFD requests, stored forecasts and speech, not only totals.
    fixed = {
        k: v
        for k, v in run.items()
        if k not in ("model", "rejoinShadow", "laneUpdates")
    }
    if run.get("review"):
        checks = run["review"]["validation"]
        if any(p["model"] != run["model"] for p in checks):
            raise ValueError("Forecast engine mismatch")
        fixed["review"] = dict(
            run["review"],
            validation=[{k: v for k, v in p.items() if k != "model"} for p in checks],
        )
    return fixed


def compare(a, b, out):
    import strategy_scores

    if strategy_scores.protocols(a, b) != "blind-400ms-v1":
        raise ValueError("Use matched blind replay inputs")
    for key in a:
        if unchanged(a[key]) != unchanged(b[key]):
            raise ValueError("Existing outputs changed in " + key)
        if any(
            p["t"] < 0
            or p["t"] > b[key]["durationMs"]
            or (p["t"] % 400 and p["t"] != b[key]["durationMs"])
            for p in b[key]["rejoinShadow"]
        ):
            raise ValueError("Off-cadence replay quote")
    return report(
        list(b.values()),
        out,
        {
            "use": "development_replay_only",
            "files": len(b),
            "base": next(iter(a.values()))["model"],
            "trial": next(iter(b.values()))["model"],
            "existingOutputsIdentical": True,
        },
    )


def live_recording(db, lock, manifest, *, in_lane=False):
    rows = []
    table = "rejoin_lane_prices" if in_lane else "rejoin_prices"
    if (
        in_lane
        and not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    ):
        return [], "no_live_quotes"
    for epoch, tick, t, issued, model, detail in db.execute(
        f"SELECT epoch,tick,at_ms,issued_ms,model,detail FROM {table} WHERE recording=? ORDER BY at_ms,tick",
        (manifest["id"],),
    ):
        if model != lock["model"]:
            return [], "different_model"
        published = issued - manifest["startedMs"]
        if min(t, published) < 0 or max(t, published) > manifest["durationMs"]:
            return [], "invalid_time"
        p = json.loads(detail)
        if (p["epoch"], p["tick"], p["t"]) != (epoch, tick, t):
            return [], "mismatched_price"
        rows.append(dict(p, issuedT=published))
    return rows, None if rows else "no_live_quotes"


def prospective(root, lock, out, register):
    """Reuse the frozen live cohort. Only the saved quotes, never a new projection."""
    import delay_scores
    import exit_scores
    import reaction_scores
    import rival_entry_scores

    from strategy_review import final_snapshot, recording_review

    rejected = set()
    collected = []
    source = root / "gp-strategy.sqlite3"
    uri = source.resolve().as_uri() + "?mode=ro" if source.is_file() else ":memory:"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rejoin_prices'"
        ).fetchone()
        for item in register:
            row = dict(item)
            prices = []
            updates = []
            if row["status"] == "logged":
                if exists:
                    m = json.loads((root / row["id"] / "manifest.json").read_bytes())
                    prices, skip = live_recording(db, lock, m)
                    if not skip:
                        updates, reason = live_recording(db, lock, m, in_lane=True)
                        if reason not in (None, "no_live_quotes"):
                            skip = reason
                else:
                    skip = "no_live_quotes"
                if skip:
                    row["status"] = skip
            if row["status"] != "logged":
                rejected.add(row["uid"])
            row["quotes"] = len(prices)
            row["updates"] = len(updates)
            collected.append((row, prices, updates))
    runs = []
    for row, prices, updates in collected:
        if row["status"] != "logged":
            continue
        if row["uid"] in rejected:
            row["status"] = "ineligible_session_part"
            continue
        path = root / row["id"]
        raw = final_snapshot(path, (path / "manifest.json").stat().st_mtime_ns)
        runs.append(
            dict(
                row,
                rejoinShadow=prices,
                laneUpdates=updates,
                review=recording_review(path),
                finalEpoch=raw["epoch"],
                rewindLimits=raw.get("rewindLimits", []),
            )
        )
    result = report(
        runs,
        out,
        {
            "use": "prospective",
            "model": lock["model"],
            "scorer": lock["scorer"],
            "recordings": dict(Counter(row["status"] for row, _, _ in collected)),
        },
    )
    ev.table(out / "register.csv", [r for r, _, _ in collected])
    entry = rival_entry_scores.prospective(root, runs, out / "entry", lock)
    timing = exit_scores.report(
        runs,
        root,
        out / "exit",
        {"use": "prospective", "model": lock["model"], "scorer": lock["scorer"]},
    )
    risk = delay_scores.report(
        runs,
        root,
        out / "delay",
        {"use": "prospective", "model": lock["model"], "scorer": lock["scorer"]},
    )
    return {
        "responses": reaction_scores.report(runs, root, out / "reaction")["horizons"]["0"],
        "delayRisk": risk["groups"]["0"]["all"],
        "exitOrder": {
            k: v["all"]["previous"] for k, v in timing["checkpoints"].items()
        },
        "currentLapEntry": entry["brierBySession"],
        "recordings": result["recordings"],
        "quotes": result["totalQuotes"],
        "routine": result["horizons"]["0"]["routine"]["maeByRace"],
    }


if __name__ == "__main__":
    import strategy_scores

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("trial", type=Path)
    args = parser.parse_args()
    result = compare(
        strategy_scores.read(args.baseline),
        strategy_scores.read(args.trial),
        args.trial / "rejoin",
    )
    print(result["files"], result["totalQuotes"], result["horizons"]["0"]["routine"])
