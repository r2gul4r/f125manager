"""Compare paired current-lap probabilities with independently observed pit entry.

Run after tests/rival_lane.py and the 400 ms trials. Never loaded by strategy.
python tests/rival_entry_scores.py PRIOR TRIAL LANES
"""

import argparse
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import mean

import rejoin_scores as rejoin
import rival_lane
import strategy_evaluation as ev

# Includes Bahrain and Spa, where restart artefacts were diagnosed in .63.
# The other tracks are sensitivity checks, not a blind validation cohort.
DISCOVERY = (3, 5, 7, 10, 11)
CLOCK = ("t", "tick", "epoch", "slot", "lap", "base", "mask", "lossMs", "safety")


def evidence(prior, pct, flags, recent, total):
    if not (
        all(type(k) is int for k in (prior, pct, flags, recent, total))
        and 0 <= prior <= 100
        and 0 <= pct <= 100
        and 0 <= recent <= total <= 23
        and flags in (0, 1, 2, 3, 4, 8)
        and bool(flags & 2) == (recent >= 2)
        and (flags != 4 or not recent)
        and (flags != 8 or not total)
        and (
            prior == pct
            or flags == 8
            or (flags == 4 if prior > pct else flags in (1, 2, 3))
        )
    ):
        raise ValueError("Invalid rival entry evidence")


def paired(q):
    """Recover the paired original prices as issued, with no model rerun."""
    prices = dict(q["prices"])
    changes = {}
    for slot, prior, flags, recent, seen in q.get("entryChanges", ()):
        if slot not in prices or slot in changes or prices[slot] == prior:
            raise ValueError("Inconsistent change list")
        evidence(prior, prices[slot], flags, recent, seen)
        changes[slot] = prior, flags, recent, seen
    return {slot: changes.get(slot, (pct, 0, 0, 0)) for slot, pct in q["prices"]}


def align(old, new):
    if rejoin.unchanged(old) != rejoin.unchanged(new):
        raise ValueError("Production outputs differ")
    count = changed = 0
    for a, b in zip(old["rejoinShadow"], new["rejoinShadow"], strict=True):
        before = paired(b)
        if (
            any(a[k] != b[k] for k in CLOCK)
            or list(before) != [slot for slot, _ in a["prices"]]
            or any(before[i][0] != price for i, price in a["prices"])
        ):
            raise ValueError(f"Different clock, exposure or prior in {new['id']}")
        count += len(before)
        changed += len(b.get("entryChanges", ()))
    return Counter(quotes=len(new["rejoinShadow"]), prices=count, changed=changed)


def outcome(run, lanes, q, slot, lap):
    """Both endpoints must belong to the same retained stretch of driving."""
    branch = ev.branch_status(q, run)
    if branch not in ("retained", "final"):
        return branch, None, None
    for start, end, number, first, last, entered in lanes[slot]:
        if not (start <= q["t"] < end and number == lap and first <= q["tick"] <= last):
            continue
        if entered not in (0, 1):
            raise ValueError("Invalid entry label")
        if ev.branch_status(dict(q, tick=last), run) not in ("retained", "final"):
            return "rewound_event", None, None
        if q.get("issuedT", 0) >= end:
            return "late_publication", None, None
        return "observed", entered, end
    return "unobserved_endpoints", None, None


def row(run, lanes, q, sample):
    slot, lap, phase, prior, pct, flags, recent, seen = sample
    evidence(prior, pct, flags, recent, seen)
    if not (
        0 <= slot < len(lanes)
        and slot != q["slot"]
        and 0 < lap < 255
        and -1 <= phase < 1000
    ):
        raise ValueError("Invalid driver sample")
    status, entered, end = outcome(run, lanes, q, slot, lap)
    return {
        "id": run["id"],
        "uid": run["uid"],
        "track": run["track"],
        "slot": slot,
        "epoch": q["epoch"],
        "tick": q["tick"],
        "t": q["t"],
        "issuedT": q.get("issuedT"),
        "lap": lap,
        "phase": phase,
        "prior": prior,
        "pct": pct,
        "flags": flags,
        "recent": recent,
        "teams": seen,
        "status": status,
        "entered": entered,
        "end": end,
    }


def samples(run, lanes, seen):
    """One first and one late probe per UID, slot and lap, across reconnects."""
    for q in run["rejoinShadow"]:
        current = set()
        for probe in q.get("entrySamples", ()):
            slot, lap, phase, prior, pct, *_ = probe
            if slot in current:
                raise ValueError("Duplicate driver sample")
            current.add(slot)
            if probe[5] == 8 and not any(
                c["player"] == slot
                and 0 < c["suspended"] < c["lap"] <= lap
                and c["before"] != c["after"]
                and c["oldSet"] != c["newSet"]
                and 0 < c["visit"]
                and c["tick"] <= q["tick"]
                for c in q.get("entryRestarts", ())
            ):
                raise ValueError("Missing timely evidence for restart adjustment")
            if (
                lap == q["lap"]
                and q["mask"] & (1 << slot)
                and (dict(q["prices"]).get(slot) != pct or paired(q)[slot][0] != prior)
            ):
                raise ValueError("Inconsistent field and exposure samples")
            r = row(run, lanes, q, probe)
            for kind in ("first", "late") if phase >= 667 else ("first",):
                key = (str(run["uid"]), slot, lap, kind)
                if key in seen:
                    continue
                # Never replace an unknown label with a later sample. A discarded
                # branch is the sole exception: that lap will be driven again.
                if r["status"] not in ("rewound", "rewound_event", "unverified_branch"):
                    seen.add(key)
                yield dict(r, sample=kind)


def visits(old, new, lanes, rows):
    quotes = {(q["epoch"], q["tick"]): q for q in new["rejoinShadow"]}
    for a, b in zip(rejoin.visits(old), rejoin.visits(new), strict=True):
        if any(
            a[k] != b[k]
            for k in (
                "tick",
                "epoch",
                "entryMs",
                "exitMs",
                "actual",
                "class",
                "status",
                "horizonMs",
                "lap",
            )
        ):
            raise ValueError("Different pre-entry clocks or rejoin labels")
        if b["status"] != "scored":
            continue
        q = quotes[b["epoch"], b["tick"]]
        before = dict(a["prices"])
        changes = paired(q)
        for slot, pct in b["prices"]:
            prior, flags, recent, total = changes[slot]
            if prior != before[slot]:
                raise ValueError("Different pre-entry probability")
            r = row(
                new, lanes, q, (slot, q["lap"], -1, prior, pct, flags, recent, total)
            )
            rows.append(
                dict(r, sample="entry" + str(b["horizonMs"]), pitClass=b["class"])
            )
        yield {
            "id": new["id"],
            "uid": new["uid"],
            "track": new["track"],
            "horizon": b["horizonMs"],
            "lap": b["lap"],
            "pitClass": b["class"],
            "actual": b["actual"],
            "original": b["base"],
            "oldRank": a["trial"],
            "newRank": b["trial"],
            "oldMae": a["absTrial"],
            "newMae": b["absTrial"],
            "oldExpected": a["expectedGain"],
            "newExpected": b["expectedGain"],
            "serviceMs": b["serviceMs"],
        }


def summary(rows, interval=False):
    good = [r for r in rows if r["status"] == "observed"]
    pairs = [
        {
            "uid": r["uid"],
            "base": ((r["prior"] - 100 * r["entered"]) / 100) ** 2,
            "trial": ((r["pct"] - 100 * r["entered"]) / 100) ** 2,
        }
        for r in good
    ]
    return {
        **ev.aggregate(pairs, interval=interval),
        "excluded": dict(
            Counter(r["status"] for r in rows if r["status"] != "observed")
        ),
        "entries": sum(r["entered"] for r in good),
        "changed": sum(r["prior"] != r["pct"] for r in good),
        "predictedBefore": sum(r["prior"] for r in good) / 100,
        "predictedAfter": sum(r["pct"] for r in good) / 100,
    }


def rank_summary(rows):
    pairs = [{"uid": r["uid"], "base": r["oldMae"], "trial": r["newMae"]} for r in rows]
    return {
        **ev.aggregate(pairs, interval=True),
        "improvedVisits": sum(r["newMae"] < r["oldMae"] for r in rows),
        "worsenedVisits": sum(r["oldMae"] < r["newMae"] for r in rows),
        "unchangedVisits": sum(r["oldMae"] == r["newMae"] for r in rows),
    }


def report(out, rows, ranks, provenance):
    by_sample = {}
    breakdown = []
    calibration = []
    for kind, group in ev.group_by(rows, "sample").items():
        independent = [r for r in group if r["track"] not in DISCOVERY]
        by_sample[kind] = {
            "all": summary(group, True),
            "otherCircuits": summary(independent, True),
            "changed": summary([r for r in group if r["prior"] != r["pct"]], True),
        }
        for key in ("track", "flags", "pitClass"):
            for value, subset in ev.group_by(
                [r for r in group if key in r], key
            ).items():
                breakdown.append(
                    dict(sample=kind, by=key, value=value, **summary(subset))
                )
        for arm in ("prior", "pct"):
            bins = ev.group_by(
                [
                    dict(r, bin=min(9, r[arm] // 10))
                    for r in group
                    if r["status"] == "observed"
                ],
                "bin",
            )
            for lo, subset in sorted(bins.items()):
                calibration.append(
                    {
                        "sample": kind,
                        "arm": arm,
                        "lowerPct": lo * 10,
                        "n": len(subset),
                        "predictedPct": round(mean(r[arm] for r in subset), 3),
                        "actualPct": round(100 * mean(r["entered"] for r in subset), 3),
                    }
                )
    result = dict(provenance, brierBySession=by_sample)
    if ranks:
        result["rejoinMaeBySession"] = {}
        for h, group in ev.group_by(ranks, "horizon").items():
            routine = [r for r in group if r["pitClass"] == "routine"]
            result["rejoinMaeBySession"][str(h)] = {
                "all": rank_summary(group),
                "routine": rank_summary(routine),
                "otherCircuitsRoutine": rank_summary(
                    [r for r in routine if r["track"] not in DISCOVERY]
                ),
            }
    out.mkdir(parents=True, exist_ok=False)
    for name, table in (
        ("samples", rows),
        ("breakdown", breakdown),
        ("calibration", calibration),
        ("rejoin", ranks),
    ):
        ev.table(out / (name + ".csv"), table)
    (out / "summary.json").write_text(json.dumps(result, indent=2), encoding="utf8")
    return result


def compare(a, b, directory, out):
    import strategy_scores

    if strategy_scores.protocols(a, b) != "blind-400ms-v1":
        raise ValueError("Matched 400 ms protocol required")
    counts = Counter()
    seen = set()
    rows = []
    ranks = []
    for key in sorted(b, key=lambda k: (b[k]["startedMs"], k)):
        old, new = a[key], b[key]
        counts.update(align(old, new))
        if new["kind"] not in (15, 16, 17, 19, 20):
            if new["rejoinShadow"]:
                raise ValueError("Non-race sample")
            continue
        data = json.loads((directory / (key + ".json")).read_bytes())
        if data["manifest"] != new["manifest"]:
            raise ValueError("Different source for pit-lane labels")
        counts["raceFiles"] += 1
        lanes = data["slots"]
        rows.extend(samples(new, lanes, seen))
        ranks.extend(visits(old, new, lanes, rows))
    return report(
        out,
        rows,
        ranks,
        {
            "use": "development_only",
            "files": len(b),
            "base": next(iter(a.values()))["model"],
            "trial": next(iter(b.values()))["model"],
            "alignment": dict(counts),
        },
    )


def prospective(root, runs, out, lock):
    # Sessions have already passed the same new-GP, UID, hash, clock and
    # recording-completeness checks as the live rejoin evaluation.
    seen = set()
    rows = []
    for run in runs:
        if not any(q.get("entrySamples") for q in run["rejoinShadow"]):
            continue
        folder = root / run["id"]
        data = rival_lane.read_recording(folder)
        if (
            data["manifest"]
            != sha256((folder / "manifest.json").read_bytes()).hexdigest()
        ):
            raise ValueError("Recording changed during evaluation")
        rows.extend(samples(run, data["slots"], seen))
    return report(
        out,
        rows,
        [],
        {"use": "prospective", "model": lock["model"], "scorer": lock["scorer"]},
    )


if __name__ == "__main__":
    import strategy_scores

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("trial", type=Path)
    parser.add_argument("lanes", type=Path)
    args = parser.parse_args()
    result = compare(
        strategy_scores.read(args.baseline),
        strategy_scores.read(args.trial),
        args.lanes,
        args.trial / "entry",
    )
    print(result["alignment"], result["brierBySession"].get("first"))
