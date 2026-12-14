"""Compare the same pre-entry signals with timed finish order, then score live updates.

python tests/exit_scores.py BASELINE_DIR TRIAL_DIR
The grader can inspect future packets. Neither application nor replay imports it.
"""

import argparse
import json
import struct
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from statistics import mean, median

import rejoin_outcomes as packets
import rejoin_scores as previous
import strategy_evaluation as ev

from exit_forecast import COLUMNS


def driver(quote, slot):
    return dict(
        zip(
            COLUMNS,
            next(c for c in quote["exitOrder"]["cars"] if c[0] == slot),
            strict=True,
        )
    )


def validate(quote, at_entry):
    p = quote["exitOrder"]
    mass = p["mass"]
    me = driver(quote, quote["slot"])
    offsets = p.get("otherLap", ())
    in_lane = {car[0] for car in p["cars"] if car[10] and car[0] != quote["slot"]}
    if not (
        1 <= len(mass) <= 24
        and 1 <= p["band"][0] <= p["rank"] <= p["band"][1] <= len(mass)
        and 1 <= p["extraSecond"] <= len(mass)
        and all(0 <= m <= 1 for m in mass)
        and abs(sum(mass) - 1) < 2e-8
        and abs(sum(i * m for i, m in enumerate(mass, 1)) - p["mean"]) < 1e-6
        and me["eta"] == me["gap"] == 0
        and me["pit"] == 100
        and (
            (at_entry and 1 <= me["phase"] <= 3) or (not at_entry and me["phase"] == 0)
        )
        and p["clock"] >= p["elapsed"] >= 0
        and len(dict(offsets)) == len(offsets)
        and all(slot in in_lane and abs(ms) <= 3_600_000 for slot, ms in offsets)
        and len(p["cars"]) == len({r[0] for r in p["cars"]})
        and all(
            len(row) == len(COLUMNS) and all(0 <= x <= 1000000 for x in row[12:14])
            for row in p["cars"]
        )
    ):
        raise ValueError("Invalid exit order or car detail")
    for level, rank in zip(
        (0.1, 0.5, 0.9), (p["band"][0], p["rank"], p["band"][1]), strict=True
    ):
        if not sum(mass[: rank - 1]) - 2e-8 <= level <= sum(mass[:rank]) + 2e-8:
            raise ValueError("Inconsistent exit quantile")


def updates(run, prices):
    by_anchor = defaultdict(list)
    seen = set()
    for q in run.get("laneUpdates", ()):
        if q.get("gapRecovery"):
            continue
        tick = q["epoch"], q["tick"]
        key = q["epoch"], q["exitOrder"]["anchor"]
        if tick in seen or tick in prices:
            raise ValueError("Overlapping lane and approach prices")
        seen.add(tick)
        validate(q, True)
        if ev.branch_status(q, run) not in ("final", "retained"):
            continue
        a = prices.get(key)
        if not a or "exitOrder" not in a:
            if "issuedT" in q:  # a busy live DB may have dropped the original
                continue
            raise ValueError("Missing replay anchor")
        if (
            any(q[k] != a[k] for k in ("slot", "lap", "safety", "lossMs"))
            or a["t"] != q["exitOrder"]["start"]
            or a["t"] >= q["t"]
            or q["tick"] <= a["tick"]
            or not -35
            <= q["exitOrder"]["clock"]
            - a["exitOrder"]["clock"]
            - q["exitOrder"]["elapsed"]
            <= 2000
        ):
            raise ValueError("Time or field mismatch")
        group = by_anchor[key]
        if group and (
            q["tick"] <= group[-1]["tick"]
            or q["exitOrder"]["elapsed"] < group[-1]["exitOrder"]["elapsed"]
        ):
            raise ValueError("Reversed visit clock")
        group.append(q)
    return by_anchor


def used_phases(group, visit):
    """Two fixed checkpoints. Never choose the best update retrospectively."""
    stages = {}
    for q in group:
        issued = max(q["t"], q.get("issuedT", 0))
        if not visit["entryMs"] <= q["t"] <= issued < visit["exitMs"]:
            continue
        if 10000 <= q["exitOrder"]["elapsed"] < 11000:
            stages.setdefault("10s", q)
        if driver(q, q["slot"])["phase"] == 3:
            stages.setdefault("released", q)
    return stages


def compare_order(v, q, anchor, stop, phase):
    p = q.get("exitOrder")
    if p:
        current = driver(q, q["slot"])
        rank = p["rank"]
        low, high = p["band"]
        rps = previous.ranked_score(len(p["mass"]), p["mass"][::-1], v["actual"])
    else:
        current = {}
        rank, low, high, rps = (v[k] for k in ("trial", "low", "high", "rankedScore"))
    return {
        **v,
        "phase": phase,
        "source": "timed" if p else "previous_fallback",
        "previous": v["trial"],
        "timed": rank,
        "preTimed": anchor.get("exitOrder", {}).get("rank", v["trial"]),
        "timedLow": low,
        "timedHigh": high,
        "timedRps": rps,
        "forecastAt": q["t"],
        "forecastIssued": q.get("issuedT"),
        "forecastTick": q["tick"],
        "wallLeadMs": v["exitMs"] - max(q["t"], q.get("issuedT", 0)),
        "elapsedMs": p["elapsed"] if p else None,
        "extraSecond": p["extraSecond"] if p else None,
        "normal": p["normal"] if p else None,
        "route": p.get("route") if p else None,
        "normalNetMs": p.get("netMs", q["lossMs"]) if p else None,
        "movementDeltaMs": current.get("movement"),
        "workMs": current.get("work"),
        "beforeMs": current.get("before"),
        "afterMs": current.get("after"),
        "ifBothQueueMs": current.get("queue"),
        "penaltyMs": current.get("penalty"),
        "actualBeforeMs": stop.get("beforeMs"),
        "actualAfterMs": stop.get("afterMs"),
        "verified": stop.get("verified"),
        "actualLaneMs": stop.get("laneMs"),
    }


def clocks(root, run, v, q, staged):
    """Measure arrival on the game clock, independently of the app timers."""
    src = root / run["id"]
    payload = (src / "manifest.json").read_bytes()
    if "manifest" in run and sha256(payload).hexdigest() != run["manifest"]:
        raise ValueError("Recording changed")
    frames = list(
        packets.window(src, json.loads(payload), max(0, q["t"] - 2000), v["exitMs"])
    )
    audit = packets.overlap(frames, q, v)
    if audit["check"] != "observed":
        return audit["check"], []
    entries, work, finished = {}, {}, set()
    player = q["slot"]
    rivals = dict(q["prices"])
    checkpoints = {price["tick"]: (row, price) for row, price in staged}
    matched = False
    end = None
    for at, packet in frames:
        seconds, tick = struct.unpack_from("<fI", packet, 15)
        if not matched:
            if tick != q["tick"] or at > q["t"]:
                continue
            matched = True
        ms = round(seconds * 1000)
        # A fair additional control for later calls: simply read the car's
        # running position on that very packet. Never substitute a later one.
        if tick in checkpoints:
            row, price = checkpoints[tick]
            position = packet[29 + player * 57 + 32]
            if (
                at <= price["t"] < v["exitMs"]
                and 1 <= position <= 24
                and abs(ms - price["exitOrder"]["clock"]) <= 1
                and packets.inside(packet, player) == (row["phase"] != "pre")
            ):
                row["positionAtTick"] = position
        for s in [player, *rivals]:
            if packets.inside(packet, s):
                entries.setdefault(s, ms)
                work[s] = max(
                    work.get(s, 0),
                    struct.unpack_from("<H", packet, 29 + s * 57 + 49)[0],
                )
            elif s in entries:
                finished.add(s)
        if (
            at == v["exitMs"]
            and not packets.inside(packet, player)
            and packet[29 + player * 57 + 32] == v["actual"]
        ):
            end = ms
            break
    if player not in entries or end is None:
        raise ValueError("Unverified lane clock")
    for row, price in staged:
        if p := price.get("exitOrder"):
            row["gameLeadMs"] = end - p["clock"]
            if row["gameLeadMs"] < 0:
                raise ValueError("Post-exit evidence")
    behind = set(json.loads(audit["behindSlots"]))
    results = []
    for s, prior in rivals.items():
        found = s in entries
        delta = entries[s] - entries[player] if found else None
        car = driver(q, s) if "exitOrder" in q else {}
        eta = car.get("eta")
        results.append(
            {
                "id": run["id"],
                "uid": v["uid"],
                "track": v["track"],
                "lap": v["lap"],
                "class": v["class"],
                "slot": s,
                "entryMs": v["entryMs"],
                "old": prior / 100,
                "new": car.get("behind", prior * 10000) / 1e6,
                "conditional": car["ifStopping"] / 1e6 if car else None,
                "observedBehind": int(s in behind),
                "enteredByExit": found,
                "predictedMs": eta,
                "observedMs": delta,
                "absMs": abs(eta - delta) if found and eta is not None else None,
                "predictedWorkMs": car.get("work"),
                "finalWorkByExitMs": work[s] if s in finished and work[s] else None,
            }
        )
        for row, later in staged[1:]:
            key = row["phase"]
            if any(c[0] == s for c in later["exitOrder"]["cars"]):
                evidence = driver(later, s)
                results[-1].update(
                    {
                        key: evidence["behind"] / 1e6,
                        key + "InLane": evidence["phase"] > 0,
                        key + "Delta": evidence["eta"],
                        key + "Work": evidence["work"],
                        key + "Before": evidence["before"],
                        key + "After": evidence["after"],
                    }
                )
    return audit["check"], results


def paired(rows, old, new, interval=False, higher=False):
    return ev.aggregate(
        [{"uid": r["uid"], "base": old(r), "trial": new(r)} for r in rows],
        interval=interval,
        higher=higher,
    )


def score(rows, interval=False):
    def error(r, key):
        return abs(r[key] - r["actual"])

    def errors(key):
        return paired(
            rows, lambda r: error(r, key), lambda r: error(r, "timed"), interval
        )

    def rate(n):
        return paired(
            rows,
            lambda r: 100 * (error(r, "previous") <= n),
            lambda r: 100 * (error(r, "timed") <= n),
            higher=True,
        )

    same_tick = [r for r in rows if r.get("positionAtTick") is not None]
    work = [
        abs(r["workMs"] - r["serviceMs"])
        for r in rows
        if r.get("workMs") is not None and r.get("serviceMs") is not None
    ]
    holds = [
        abs((r["beforeMs"] + r["afterMs"]) - (r["actualBeforeMs"] + r["actualAfterMs"]))
        for r in rows
        if all(
            r.get(k) is not None
            for k in ("beforeMs", "afterMs", "actualBeforeMs", "actualAfterMs")
        )
    ]
    return {
        "rows": len(rows),
        "sources": dict(Counter(r["source"] for r in rows)),
        "previous": errors("previous"),
        "production": errors("base"),
        "timedAtEntry": errors("preTimed"),
        "runningPosition": paired(
            same_tick,
            lambda r: error(r, "positionAtTick"),
            lambda r: error(r, "timed"),
            interval,
        ),
        "work": {"rows": len(work), "medianAbsMs": mid(work)},
        "stationaryOutsideWork": {"rows": len(holds), "medianAbsMs": mid(holds)},
        "rankedScore": paired(
            rows, lambda r: r["rankedScore"], lambda r: r["timedRps"], interval
        ),
        "exactPct": rate(0),
        "withinOnePct": rate(1),
        "better": sum(error(r, "previous") > error(r, "timed") for r in rows),
        "worse": sum(error(r, "previous") < error(r, "timed") for r in rows),
        "changed": sum(r["previous"] != r["timed"] for r in rows),
        "medianLeadMs": mid(r.get("gameLeadMs") for r in rows),
        "bandHit": sum(r["timedLow"] <= r["actual"] <= r["timedHigh"] for r in rows),
        "stressWorse": sum(
            r["extraSecond"] is not None and r["extraSecond"] > r["timed"] for r in rows
        ),
    }


def mid(values):
    rows = [v for v in values if v is not None]
    return median(rows) if rows else None


def order_stats(cars):
    early = [r for r in cars if r["enteredByExit"]]
    offsets = [r["absMs"] for r in early if r["absMs"] is not None]

    def brier(r, k):
        return (r[k] - r["observedBehind"]) ** 2

    return {
        "priced": len(cars),
        "entriesByExit": len(early),
        "enteredAndBehind": sum(r["observedBehind"] for r in early),
        "behindBrier": paired(
            cars, lambda r: brier(r, "old"), lambda r: brier(r, "new"), True
        ),
        "timedOffsets": len(offsets),
        "medianAbsArrivalMs": mid(offsets),
        "meanAbsArrivalMs": round(mean(offsets), 2) if offsets else None,
        "withinOneSecond": sum(v <= 1000 for v in offsets),
        "completedWorkByExit": sum(r["finalWorkByExitMs"] is not None for r in cars),
    }


def additional(run, v, anchors, lane):
    """A later supplemented price never replaces a comparable earlier prediction."""
    if (
        v["horizonMs"]
        or v["status"] not in ("stale", "no_pre_entry_quote")
        or v["class"] == "flag_change"
        or v["entryMs"] is None
    ):
        return []
    price = previous.select(anchors, v["entryMs"], 0)
    if (
        not price
        or not 0 < v["entryMs"] - price["t"] <= previous.MAX_AGE
        or price["lap"] != v["lap"]
        or price["safety"] != v["safety"]
    ):
        return []
    group = lane.get((price["epoch"], price["tick"]), ())
    checkpoints = {"pre": price, **used_phases(group, v)}
    rows = []
    for checkpoint, p in checkpoints.items():
        row = {
            k: v[k]
            for k in (
                "id",
                "uid",
                "track",
                "lap",
                "entryMs",
                "exitMs",
                "class",
                "safety",
                "wet",
                "actual",
                "status",
            )
        }
        rows.append(
            dict(
                row,
                phase=checkpoint,
                forecastAt=p["t"],
                forecastTick=p["tick"],
                epoch=p["epoch"],
                timed=p["exitOrder"]["rank"],
                signals={k: len(a) for k, a in price["gapRecovery"].items()},
                absError=abs(p["exitOrder"]["rank"] - v["actual"]),
            )
        )
    return rows


def supplemental_metrics(rows):
    result = {}
    for phase, group in ev.group_by(rows, "phase").items():
        sessions = ev.group_by(group, "uid")
        result[phase] = {
            "rows": len(group),
            "uids": len(sessions),
            "exact": sum(r["absError"] == 0 for r in group),
            "withinOne": sum(r["absError"] <= 1 for r in group),
            "mae": round(
                mean(mean(r["absError"] for r in s) for s in sessions.values()), 5
            ),
        }
    return result


def behind_stats(cars):
    results = {}
    for phase in ("10s", "released"):
        selected = [r for r in cars if r.get(phase) is not None]
        peers = [r for r in selected if r["enteredByExit"]]
        known = [r for r in peers if r[phase + "InLane"]]
        results[phase] = {
            "priced": len(selected),
            "entriesByExit": len(peers),
            "oldCorrect": sum((r["old"] > 0.5) == r["observedBehind"] for r in peers),
            "timedCorrect": sum((r[phase] > 0.5) == r["observedBehind"] for r in peers),
            "alreadyEntered": len(known),
            "knownCorrect": sum((r[phase] > 0.5) == r["observedBehind"] for r in known),
            "behindBrier": paired(
                selected,
                lambda r: (r["old"] - r["observedBehind"]) ** 2,
                lambda r, field=phase: (r[field] - r["observedBehind"]) ** 2,
                True,
            ),
            "arrivalErrorMs": mid(
                abs(r[phase + "Delta"] - r["observedMs"]) for r in known
            ),
        }
    return results


def graded(run, root, counts, extra):
    quotes = run["rejoinShadow"]
    counts["pre"] += len(quotes)
    recovered = [q for q in run.get("laneUpdates", ()) if q.get("gapRecovery")]
    counts["recoveredApproach"] += len(recovered)
    counts["lane"] += len(run.get("laneUpdates", ())) - len(recovered)
    prices = {}
    for q in [*quotes, *recovered]:
        key = q["epoch"], q["tick"]
        if key in prices:
            raise ValueError("Duplicate or overlapping pre-entry quote")
        prices[key] = q
        if "exitOrder" in q:
            counts["priced"] += int(not q.get("gapRecovery"))
            counts["otherLapComparisons"] += len(q["exitOrder"].get("otherLap", ()))
            validate(q, False)
            if (q["tick"], q["t"]) != (
                q["exitOrder"]["anchor"],
                q["exitOrder"]["start"],
            ):
                raise ValueError("Wrong approach tick")
    recovered = sorted(
        (q for q in recovered if ev.branch_status(q, run) in ("final", "retained")),
        key=lambda q: q["t"],
    )
    lane = updates(run, prices)
    stops = {s.get("entryMs"): s for s in (run.get("review") or {}).get("pits", ())}
    for v in previous.visits(run):
        if v["status"] != "scored":
            extra.extend(additional(run, v, recovered, lane))
            yield [dict(v, phase="pre")], []
            continue
        key = v["epoch"], v["tick"]
        q = prices[key]
        stop = stops[v["entryMs"]]
        staged = [(compare_order(v, q, q, stop, "pre"), q)]
        competitors = []
        if v["horizonMs"] == 0:
            for phase, update in used_phases(lane.get(key, ()), v).items():
                staged.append((compare_order(v, update, q, stop, phase), update))
            if "exitOrder" in q:
                status, competitors = clocks(root, run, v, q, staged)
            else:
                status = "no_timing"
            counts[status] += 1
        yield [r for r, _ in staged], competitors


def report(runs, root, out, provenance):
    counts = Counter()
    all_rows = []
    cars = []
    extra = []
    for run in runs:
        for samples, rivals in graded(run, root, counts, extra):
            all_rows.extend(samples)
            cars.extend(rivals)
    out.mkdir(exist_ok=True, parents=True)
    results = {}
    breakdown = []
    sensitivity = []
    for h, phase in [
        *((i, "pre") for i in previous.HORIZONS),
        (0, "10s"),
        (0, "released"),
    ]:
        group = [r for r in all_rows if r["horizonMs"] == h and r["phase"] == phase]
        scored = [r for r in group if r["status"] == "scored"]
        key = str(h) if phase == "pre" else phase
        results[key] = {
            "coverage": dict(Counter(r["status"] for r in group)),
            "all": score(scored, True),
            "strict": score([r for r in scored if r["source"] == "timed"], True),
            "routine": score([r for r in scored if r["class"] == "routine"], True),
        }
        for category in ("track", "class", "safety", "wet"):
            for label, subset in ev.group_by(scored, category).items():
                m = score(subset)
                breakdown.append(
                    {
                        "phase": key,
                        "category": category,
                        "label": label,
                        "production": m["production"]["base"],
                        **m["previous"],
                    }
                )
        for skipped in sorted({r["track"] for r in scored}):
            for name, sub in (
                ("all", scored),
                ("routine", [r for r in scored if r["class"] == "routine"]),
            ):
                subset = [r for r in sub if r["track"] != skipped]
                m = score(subset)
                sensitivity.append(
                    {
                        "phase": key,
                        "subset": name,
                        "without": skipped,
                        "production": m["production"]["base"],
                        **m["previous"],
                    }
                )
    summary = {
        **provenance,
        "counts": dict(counts),
        "checkpoints": results,
        "order": order_stats(cars),
        "duringVisit": behind_stats(cars),
        "additionalWithoutBaseline": supplemental_metrics(extra),
        "units": "Ranks are absolute errors per race UID. Clocks are game ms unless labelled wall. No claim about an alternative finish.",
        "checkpointsUsed": "Strictly before entry (0, -5 and -10 s), first lane clock in [10,11) s and first observed end of work before exit. Explicit fallback at entry only.",
        "uncertainty": "10,000 paired UID bootstrap replicates. Rank bands condition on chosen service and holds. Unexpected mistakes are not in those bands.",
    }
    ev.table(out / "visits.csv", all_rows)
    ev.table(out / "recovered.csv", extra)
    ev.table(out / "cars.csv", cars)
    ev.table(out / "groups.csv", breakdown)
    ev.table(out / "without-track.csv", sensitivity)
    (out / "summary.json").write_text(
        json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8"
    )
    return summary


def compare(baseline, trial, root):
    import strategy_scores

    ids = sorted(p.name for p in baseline.glob("[0-9]*-*.json"))
    if not ids or ids != sorted(p.name for p in trial.glob("[0-9]*-*.json")):
        raise ValueError("Unmatched replay files")
    meta = {
        "use": "development_only",
        "files": len(ids),
        "existingOutputAndEntryOddsIdentical": True,
    }

    def matched():
        for name in ids:
            a, b = (
                json.loads((directory / name).read_bytes())
                for directory in (baseline, trial)
            )
            k = Path(name).stem
            if (
                a["id"] != k
                or strategy_scores.protocols({k: a}, {k: b}) != "blind-400ms-v1"
            ):
                raise ValueError("Different recording or clocks")
            for name_key, r in (("baseline", a), ("trial", b)):
                if meta.setdefault(name_key, r["model"]) != r["model"]:
                    raise ValueError("Mixed models")
            if previous.unchanged(a) != previous.unchanged(b):
                raise ValueError("Existing strategy output changed in " + k)
            for left, right in zip(a["rejoinShadow"], b["rejoinShadow"], strict=True):
                if {k: v for k, v in left.items() if k != "exitOrder"} != {
                    k: v for k, v in right.items() if k != "exitOrder"
                }:
                    raise ValueError("Approach, prior or entry odds changed in " + k)
            for series in ("laneUpdates", "rejoinShadow"):
                if any(
                    q["t"] < 0
                    or q["t"] > b["durationMs"]
                    or (q["t"] % 400 and q["t"] != b["durationMs"])
                    for q in b[series]
                ):
                    raise ValueError("Off-cadence replay forecast")
            yield b

    return report(matched(), root, trial / "rejoin" / "exit", meta)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("trial", type=Path)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "recordings",
    )
    args = parser.parse_args()
    result = compare(args.baseline, args.trial, args.root)
    print(result["counts"], result["order"])
    for label, group in result["checkpoints"].items():
        print(label, group["all"]["previous"], group["routine"]["previous"])
