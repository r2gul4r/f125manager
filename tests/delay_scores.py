"""Grade paired pre-entry prices. The application never imports this module.

python tests/delay_scores.py BASE TRIAL
Scores original releases and separately checks traffic at the recorded merge
marker. Fixed-flow checks are sensitivities, never counterfactual race results.
"""

import argparse
import json
import math
import struct
from collections import Counter
from itertools import pairwise
from pathlib import Path

import exit_scores
import rejoin_outcomes
import rejoin_scores
import strategy_evaluation as ev
import strategy_scores

ROOT = Path(__file__).resolve().parents[1]
SHOCKS = (1000, 2000, 4000)


def check_risk(price):
    if not (risk := price.get("delayRisk")):
        raise ValueError("Missing service sensitivity at a valid pre-entry price")
    probes = risk["probes"]
    if not (
        len(probes) == 4
        and probes[0][0] == price["rank"]
        and probes[1][0] == price["extraSecond"]
        and all(
            a <= b
            for first, second in pairwise(probes)
            for a, b in zip(first, second, strict=True)
        )
    ):
        raise ValueError("Wrong nominal price or non-monotone sensitivity")
    forecasts = list(probes)
    if "estimate" in risk:
        mass = risk["mass"]
        forecasts.append(risk["estimate"])
        if not (
            4 <= risk["n"] <= 24
            and len(risk["excess"]) <= risk["n"]
            and len(mass) == len(price["mass"])
            and abs(sum(mass) - 1) < 2e-8
            and all(0 <= p <= 1 for p in mass)
            and risk["band"][0] <= risk["estimate"][0] <= risk["band"][1]
            and risk["estimate"][0] >= price["rank"]
        ):
            raise ValueError("Invalid empirical price")
    for rank, loss, p1, p2 in forecasts:
        if not (
            1 <= rank <= len(price["mass"])
            and 0 <= loss <= len(price["mass"]) - 1
            and 0 <= p2 <= p1 <= 1000000
        ):
            raise ValueError("Invalid loss support")


def phase_price(visit, q):
    p = q.get("exitOrder")
    # Frozen stage 3 has an explicit fallback for an unavailable clock.
    if p:
        baseline, band, mass = p["rank"], p["band"], p["mass"]
        risk = p["delayRisk"]
    else:
        baseline, band = q["projected"], q["range"]
        mass = [0.0] * (q["base"] - len(q["gainMass"])) + q["gainMass"][::-1]
        risk = {}
    method = "sample" if "estimate" in risk else "no_cohort" if p else "no_clock"
    adjusted = risk["estimate"][0] if method == "sample" else baseline
    changed = risk.get("mass", mass)
    lo, hi = risk.get("band", band)
    actual = visit["actual"]
    row = {
        "method": method,
        "n": risk.get("n"),
        "existing": baseline,
        "adjusted": adjusted,
        "existingAbs": abs(actual - baseline),
        "adjustedAbs": abs(actual - adjusted),
        "existingBand": band,
        "adjustedBand": [lo, hi],
        "normalInBand": int(band[0] <= actual <= band[1]),
        "inBand": int(lo <= actual <= hi),
        "normalWidth": band[1] - band[0],
        "width": hi - lo,
        "existingRps": rejoin_scores.ranked_score(len(mass), mass[::-1], actual),
        "adjustedRps": rejoin_scores.ranked_score(len(changed), changed[::-1], actual),
    }
    # Observe the event "actual exit is >= k worse than the earlier median".
    # Never label this outcome as a crew mistake or as the causal effect of delay.
    for k in (1, 2):
        target = baseline + k
        row[f"down{k}"] = int(actual >= target)
        row[f"existingP{k}"] = sum(mass[target - 1 :])
        row[f"adjustedP{k}"] = sum(changed[target - 1 :])
    for ms, (rank, loss, p1, p2) in zip((0, *SHOCKS), risk.get("probes", ())):
        row[f"rank{ms}"] = rank
        row[f"places{ms}"] = loss
        row[f"p1_{ms}"] = p1 / 1e6
        row[f"p2_{ms}"] = p2 / 1e6
    if "estimate" in risk:
        row["jointExcess"] = risk["excess"]
        row["lostMean"] = risk["estimate"][1]
        row["lossTwoChance"] = risk["estimate"][3] / 1e6
    return row


def comparison(rows, intervals=False):
    def pair(first, second, higher=False, ci=False):
        return exit_scores.paired(rows, first, second, intervals and ci, higher)

    result = {
        "mae": pair(lambda r: r["existingAbs"], lambda r: r["adjustedAbs"], ci=True),
        "rps": pair(lambda r: r["existingRps"], lambda r: r["adjustedRps"], ci=True),
        "coverage": pair(
            lambda r: r["normalInBand"], lambda r: r["inBand"], higher=True
        ),
        "width": pair(lambda r: r["normalWidth"], lambda r: r["width"]),
        "exact": [
            sum(r[k] == r["actual"] for r in rows) for k in ("existing", "adjusted")
        ],
        "withinOne": [
            sum(abs(r[k] - r["actual"]) <= 1 for r in rows)
            for k in ("existing", "adjusted")
        ],
        "methods": dict(Counter(r["method"] for r in rows)),
        "changedMedians": sum(r["existing"] != r["adjusted"] for r in rows),
    }
    for k in (1, 2):
        result[f"down{k}"] = sum(r[f"down{k}"] for r in rows)
        result[f"brier{k}"] = pair(
            lambda r, n=k: (r[f"existingP{n}"] - r[f"down{n}"]) ** 2,
            lambda r, n=k: (r[f"adjustedP{n}"] - r[f"down{n}"]) ** 2,
            ci=True,
        )
    return result


def traffic_after_exit(root, run, visit, q):
    """Number of actual following cars reaching the fixed merge marker in 1/2/4 s.

    Holding this driver's release fixed for longer can change rivals' actions.
    This is a check of nearby traffic only. Use official lap and lap distance,
    the packet clock and the first verified exit. A reset or gap ends coverage.
    """
    path = root / run["id"]
    manifest = json.loads((path / "manifest.json").read_bytes())
    slot = q["slot"]
    end = visit["exitMs"]

    def location(packet, i):
        offset = 29 + i * 57
        at = struct.unpack_from("<f", packet, offset + 20)[0]
        return (packet[offset + 33], at) if math.isfinite(at) else None

    clock = None
    marker = None
    left = set()
    passed = set()
    result = {}
    for t, packet in rejoin_outcomes.window(path, manifest, end, end + 12_000):
        sec, tick = struct.unpack_from("<fI", packet, 15)
        now = round(sec * 1000)
        if packet[27] != slot:
            break
        if clock is None:
            if t != end:
                break
            if (
                rejoin_outcomes.inside(packet, slot)
                or packet[29 + slot * 57 + 32] != visit["actual"]
            ):
                continue
            marker = location(packet, slot)
            if marker is None or marker[1] < 0:
                break
            clock = now
            prev = now, tick
            for s in range(24 if manifest["format"] == 2026 else 22):
                start = 29 + s * 57
                if packet[start + 45] == 2 and packet[start + 32] > visit["actual"]:
                    at = location(packet, s)
                    if at is None or at >= marker:
                        return {}
                    left.add(s)
            continue
        if tick < prev[1] or not 0 <= now - prev[0] <= 350:
            break
        prev = now, tick
        # Never count a crossing after the end of the test interval.
        for ms in SHOCKS:
            if now - clock > ms and ms not in result:
                result[ms] = len(passed)
        if now - clock > max(SHOCKS):
            break
        for s in left - passed:
            at = location(packet, s)
            if at is None or packet[29 + s * 57 + 45] != 2:
                return result
            if at >= marker:
                passed.add(s)
    return result


def grade(run, root, counts, traffic, recovered):
    by_tick = {}
    anchors = []
    for q in run.get("laneUpdates", ()):
        if q.get("gapRecovery"):
            check_risk(q["exitOrder"])
            counts["recoveredQuotes"] += 1
            if ev.branch_status(q, run) in ("final", "retained"):
                anchors.append(q)
                by_tick[q["epoch"], q["tick"]] = q
    anchors.sort(key=lambda a: a["t"])
    for q in run["rejoinShadow"]:
        by_tick[q["epoch"], q["tick"]] = q
        if p := q.get("exitOrder"):
            check_risk(p)
            counts["timed"] += 1
            r = p["delayRisk"]
            counts["cohort"] += "estimate" in r
            counts["queueExposure"] += r["probes"][0][2] > 0
            counts["twoSecondRisk"] += r["probes"][2][0] > p["rank"]
    for v in rejoin_scores.visits(run):
        if v["status"] != "scored":
            # Keep fallback gaps apart. An anchor reconstructed from timing
            # and passage signals must never replace a measured gap.
            for row in exit_scores.additional(run, v, anchors, {}):
                price = by_tick[row["epoch"], row["forecastTick"]]
                recovered.append({**row, **phase_price(v, price)})
            yield v
            continue
        q = by_tick[v["epoch"], v["tick"]]
        detail = phase_price(v, q)
        if v["horizonMs"] == 0 and "exitOrder" in q:
            flow = traffic_after_exit(root, run, v, q)
            for ms, observed in flow.items():
                # For this diagnostic condition on the actual recorded flow.
                # Queue is already present at the reference release.
                predicted = detail[f"places{ms}"] - detail["places0"]
                traffic.append(
                    {
                        **{
                            k: v[k]
                            for k in ("id", "uid", "lap", "class", "track", "entryMs")
                        },
                        "ms": ms,
                        "observed": observed,
                        "predicted": round(predicted, 6),
                        "abs": abs(observed - predicted),
                    }
                )
        yield {**v, **detail}


def report(runs, root, out, provenance):
    out.mkdir(exist_ok=True, parents=True)
    traffic, rows, reviews, recovered = [], [], [], []
    counts = Counter()
    for run in runs:
        rows.extend(grade(run, root, counts, traffic, recovered))
        for check in run.get("delayReviews", ()):
            reviews.append(
                {
                    **check,
                    "id": run["id"],
                    "track": run["track"],
                    "branch": ev.branch_status(check, run),
                }
            )
    usable = [r for r in reviews if r["branch"] in ("final", "retained")]
    result = {
        **provenance,
        "quotes": dict(counts),
        "units": "Per session, not per tick. MAE in places. Lower RPS/Brier is better. Coverage and width refer to the 10/90% band.",
        "risk": "Loss probes use identical rival choices versus a free box. Downside scores use observed rank worse than the nominal median, regardless of cause. Four eligible cars required for the empirical mixture.",
        "reviews": {
            "all": len(reviews),
            "retained": len(usable),
            "exposed": sum(r["exposed"] > 0 for r in usable),
            "examinedOptions": sum(r["options"] for r in usable),
            "exposedOptions": sum(r["exposed"] for r in usable),
            "bestGuard": sum((r["risk"] or {}).get("guardMs", 0) > 0 for r in usable),
            "guardChangedChoice": sum(
                bool(r["without"])
                and (r["without"]["change"], r["without"]["attackId"])
                != (r["change"], r["attackId"])
                for r in usable
            ),
            "neutralBlocked": sum(bool(r["neutral"]) for r in usable),
        },
        "groups": {},
        "recovered": {
            "all": comparison(recovered),
            "class": {
                str(k): comparison(g)
                for k, g in ev.group_by(recovered, "class").items()
            },
        },
    }
    sensitivity = []
    for h in rejoin_scores.HORIZONS:
        group = [v for v in rows if v["horizonMs"] == h]
        valid = [v for v in group if v["status"] == "scored"]
        result["groups"][str(h)] = {
            "status": dict(Counter(v["status"] for v in group)),
            "all": comparison(valid, True),
            "empirical": comparison([r for r in valid if r["method"] == "sample"]),
            **{
                field: {
                    str(k): comparison(g) for k, g in ev.group_by(valid, field).items()
                }
                for field in ("class", "track", "safety", "wet")
            },
        }
        for track in sorted({r["track"] for r in valid}):
            apart = comparison([r for r in valid if r["track"] != track])
            sensitivity.append(
                {
                    "horizon": h,
                    "without": track,
                    **{
                        k + "_" + part: apart[k][part]
                        for k in ("mae", "rps", "brier2")
                        for part in ("base", "trial")
                    },
                }
            )
    result["flow"] = {}
    for ms, group in ev.group_by(traffic, "ms").items():
        cohorts = {
            "all": group,
            "routine": [v for v in group if v["class"] == "routine"],
        }
        result["flow"][str(ms)] = {
            k: {
                "actualNonzero": sum(r["observed"] > 0 for r in v),
                "absErrorVsNoCars": exit_scores.paired(
                    v, lambda r: r["observed"], lambda r: r["abs"], True
                ),
            }
            for k, v in cohorts.items()
        }
    for name, values in (
        ("visits", rows),
        ("recovered", recovered),
        ("lead", traffic),
        ("decisions", reviews),
        ("without-track", sensitivity),
    ):
        ev.table(out / (name + ".csv"), values)
    (out / "summary.json").write_text(
        json.dumps(result, indent=2, allow_nan=False), encoding="utf8"
    )
    return result


def matched(base, trial, summary):
    files = sorted(p.name for p in base.glob("[0-9]*-*.json"))
    if not files or files != sorted(p.name for p in trial.glob("[0-9]*-*.json")):
        raise ValueError("Mismatched recording library")
    for name in files:
        a, b = (json.loads((d / name).read_bytes()) for d in (base, trial))
        key = Path(name).stem
        if strategy_scores.protocols({key: a}, {key: b}) != "blind-400ms-v1":
            raise ValueError("Requires a blind 400ms replay")
        for field in (
            "id",
            "uid",
            "manifest",
            "ticks",
            "durationMs",
            "excludedSeeds",
            "official",
            "rewindLimits",
            "finalEpoch",
        ):
            if a[field] != b[field]:
                raise ValueError(f"Changed {field} in {key}")
        for label, r in (("base", a), ("trial", b)):
            if summary.setdefault(label, r["model"]) != r["model"] or r["errors"]:
                raise ValueError("Mixed versions or replay failures")
        if a["id"] != key or b["ticks"] != (b["durationMs"] + 399) // 400 + 1:
            raise ValueError("Invalid file name or cadence")
        for p, q in zip(a["rejoinShadow"], b["rejoinShadow"], strict=True):
            prev = p.get("exitOrder")
            new = q.get("exitOrder")
            if new and {k: v for k, v in new.items() if k != "delayRisk"} != prev:
                raise ValueError("Changed nominal approach: " + key)
            if bool(prev) != bool(new) or {
                k: v for k, v in p.items() if k != "exitOrder"
            } != {k: v for k, v in q.items() if k != "exitOrder"}:
                raise ValueError("Changed entry odds or coverage: " + key)
            summary["pairedQuotes"] += 1
        for old, live in zip(a["laneUpdates"], b["laneUpdates"], strict=True):
            if live.get("gapRecovery"):
                # Only the supplementary pre-entry forecasts gain delay risk.
                current = {
                    k: v for k, v in live["exitOrder"].items() if k != "delayRisk"
                }
                live = {**live, "exitOrder": current}
            if old != live:
                raise ValueError("In-lane calculation drift: " + key)
        for col in ("mfdRequests", "alerts", "radioLinks", "rivalDigests"):
            summary[col + "ChangedFiles"] += int(a[col] != b[col])
        summary["files"] += 1
        yield b


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("trial", type=Path)
    args = parser.parse_args()
    meta = {
        "use": "development",
        "files": 0,
        "pairedQuotes": 0,
        **{
            c + "ChangedFiles": 0
            for c in ("mfdRequests", "alerts", "radioLinks", "rivalDigests")
        },
    }
    runs = list(matched(args.baseline, args.trial, meta))
    out = args.trial / "rejoin"
    record = report(runs, ROOT / "data/recordings", out / "delay", meta)
    print(meta, record["reviews"], record["groups"]["0"]["all"], flush=True)
    rejoin_scores.report(runs, out, meta)
    exit_scores.report(runs, ROOT / "data/recordings", out / "exit", meta)


if __name__ == "__main__":
    main()
