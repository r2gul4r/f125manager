"""Offline acceptance checks on saved 400 ms strategy replays."""

import argparse
import json
import re
from collections import Counter
from itertools import pairwise
from math import isclose, isfinite
from pathlib import Path
from statistics import mean

import strategy_evaluation as evaluation
import strategy_scores


def read(root):
    return {
        r["id"]: r
        for p in root.glob("[0-9]*-*.json")
        if (r := json.loads(p.read_bytes()))
    }


def paired(reference, trial):
    if trial.keys() != reference.keys():
        return {"status": "different_recordings"}
    if any("protocol" in r for batch in (reference, trial) for r in batch.values()):
        try:
            strategy_scores.protocols(reference, trial)
        except ValueError as exc:
            return {"status": "not_scored", "reason": str(exc)}
    if all(
        "outcome" in r and "lapStats" in reference.get(k, {}) for k, r in trial.items()
    ) and any(trial):
        return evaluation.rank_metrics(list(evaluation.prices(reference, trial)))

    def records(rows):
        return {
            (rid, r["t"], r["lap"]): r
            for rid, row in rows.items()
            for r in row["matched"]
        }

    a, b = records(reference), records(trial)
    keys = [
        k
        for k in sorted(a.keys() & b.keys())
        if a[k]["actual"] == b[k]["actual"] and a[k]["stops"] == b[k]["stops"]
    ]

    def stats(sample):
        return {
            "n": len(sample),
            "races": len({trial[k[0]]["uid"] for k in sample}),
            "mae": [
                round(mean(abs(x[k]["rank"] - x[k]["actual"]) for k in sample), 5)
                if sample
                else None
                for x in (a, b)
            ],
        }

    return {"all": stats(keys), "beforeStop": stats([k for k in keys if a[k]["stops"]])}


BOX = re.compile(
    r"Box (this lap|next lap|on lap [0-9]+|in [0-9]+ laps)"
    r"(?: for |\. )(soft|medium|hard|intermediate|wet) tyres\.",
    re.IGNORECASE,
)


def announced_stops(lap, text):
    """Decode the instruction independently of the live message builder."""
    for when, tyre in BOX.findall(text.lower()):
        if when == "this lap":
            at = lap
        elif when == "next lap":
            at = lap + 1
        elif when.startswith("in "):
            at = lap + int(when.split()[1])
        else:
            at = int(when.split()[-1])
        yield {"lap": at, "tyre": tyre[0].upper()}


def check_delivery(row, problems, totals):
    """Reconcile every request with the schedule active at that instant.

    A scheduled lap passing is not evidence that a service took place. Only
    the observed stop count can advance the target without a new revision.
    """
    rid = row["id"]
    commits = {d["revision"]: d for d in row["commits"]}
    for req in row.get("mfdRequests", ()):
        totals["mfdRequests"] += 1
        d = commits.get(req["revision"])
        if d is None:
            problems.append([rid, req["revision"], "orphan MFD request"])
            continue
        index = req["observedVisits"] - d["visits"]
        expected = d["stops"][index] if 0 <= index < len(d["stops"]) else None
        if (
            req["at"] < req["lap"]
            or d["epoch"] > req["epoch"]
            or expected != {"lap": req["at"], "tyre": req["tyre"]}
        ):
            problems.append([rid, req["revision"], "wrong MFD service", req, expected])
    if "radioLinks" in row and len(row["radioLinks"]) != len(row["alerts"]):
        problems.append([rid, "radio association count"])
    last_hold = None
    for link, alert in zip(row.get("radioLinks", ()), row["alerts"]):
        totals["radio"] += 1
        t, session, lap, revision = link
        d = commits.get(revision)
        if (
            d is None
            or d["t"] > t
            or t != alert[0]
            or [session, lap] != alert[1][:2]
            or session.split("/")[0] != str(row["uid"])
        ):
            problems.append([rid, t, "orphan radio"])
        elif (
            d["stops"] and d["stops"][0]["lap"] < lap and "Box this lap" in alert[1][-1]
        ):
            problems.append([rid, t, "expired box instruction"])
        else:
            text = alert[1][-1]
            if text == "Stay out.":
                totals["stayOut"] += 1
                if last_hold and last_hold[0] == revision and last_hold[1] <= lap:
                    problems.append([rid, t, "repeated hold", revision, lap])
                last_hold = (revision, lap)
            else:
                last_hold = None
            if "Final lap." in text:
                totals["finalLap"] += 1
            spoken = list(announced_stops(lap, text))
            if text.count("Box ") != len(spoken):
                problems.append([rid, t, "unparsed box instruction", text])
            for stop in spoken:
                gap = stop["lap"] - lap
                totals[{0: "boxThis", 1: "boxNext"}.get(gap, "boxLater")] += 1
                if gap < 0 or stop not in d["stops"]:
                    problems.append([rid, t, "wrong radio service", stop, d["stops"]])
    active = set()
    for change in (row.get("review") or {}).get("changes", ()):
        revision = change["revision"]
        totals["activeRevisions"] += 1
        if (
            revision not in commits
            or revision in active
            or (change.get("replaces") and change["replaces"] not in active)
        ):
            problems.append([rid, revision, "invalid revision chain"])
        active.add(revision)
        if change.get("finishError") is not None and not change["matched"]:
            problems.append([rid, revision, "unverified result"])
        for event in change["events"]:
            detail = event["detail"]
            kind = event["kind"]
            totals["trace_" + kind] += 1
            if kind == "mfd":
                totals["queue_" + detail["phase"]] += 1
            if condition := detail.get("condition"):
                totals["pit_" + condition["state"]] += 1
                if condition.get("blocked"):
                    totals["blocked_" + condition["blocked"]] += 1
            if shadow := detail.get("shadow"):
                totals[
                    "shadow_different" if shadow["different"] else "shadow_same"
                ] += 1


def valid_expectation(comparison):
    """Reconstruct E[places] from both ranks and both sides of the distribution."""
    ev = comparison.get("expected") or {}
    try:
        probs = [ev[k+"Probability"] for k in ("gain","same","loss")]
        if not (all(0 <= p <= 1 for p in probs) and isclose(sum(probs),1,abs_tol=1e-8)):
            return False
        for p, field in ((probs[0],"placesWon"),(probs[2],"placesLost")):
            if not p-1e-9 <= ev[field] <= 23*p+1e-9:
                return False
        if not all(1-1e-9 <= ev[k] <= 24+1e-9 for k in ("holdRank","attackRank")):
            return False
        gain = ev["gain"]
        if not all(isclose(value,gain,abs_tol=1e-8) for value in (
            ev["holdRank"] - ev["attackRank"], ev["placesWon"] - ev["placesLost"],
        )):
            return False
        after = ev["gainAfterError"]
        if comparison.get("thresholdMs") is None:
            if after is not None:
                return False
        elif after is None or not isfinite(after) or after > gain+1e-8:
            return False
        if comparison.get("change"):
            resolution = ev["samplingResolution"]
            guard = ev["samplingGuard"]
            return (isclose(comparison["bestEligibleGain"],gain,abs_tol=1e-8) and gain>0
                    and resolution >= 0 and isclose(guard, 2 * resolution, abs_tol=1e-9)
                    and (gain if after is None else after) > guard + 1e-9)
        return True
    except (KeyError, ValueError, TypeError):
        return False


def supported_attack(c):
    if not c.get("change") or c.get("thresholdMs") is None:
        return False
    if "rankModel" in c or "expected" in c:
        return valid_expectation(c)
    return c["gainMs"] > c["thresholdMs"] and c["attackRanks"][2] < c["holdRanks"][2]


def verify(trial, references, *, fail_on_rapid=False):
    problems = []
    rapid = []
    calls = Counter()
    candidates = []
    holds = Counter()
    confirmed = Counter()
    shadow = Counter()
    delivery = Counter()
    for rid, row in sorted(trial.items()):
        for tag, ref in references.items():
            if rid not in ref or any(
                row.get(k) != ref[rid].get(k)
                for k in ("uid", "ticks", "manifest", "official")
            ):
                problems.append([rid, tag, "different raw input or finish"])
        for e in row["errors"]:
            problems.append([rid, *e])
        if row.get("protocol") == "blind-400ms-v1":
            if row["ticks"] != (row["durationMs"] + 399) // 400 + 1:
                problems.append([rid, "unexpected sampling cadence"])
            if sum(x[1] for x in row.get("rivalDigests", [])) != row["rivalForecasts"]:
                problems.append([rid, "missing rival evidence"])
            review = row.get("review") or {}
            for price in review.get("validation", []):
                if (
                    price["origin"] != "replay"
                    or price["model"] != row["model"]
                    or not 0 <= price["t"] <= row["durationMs"]
                    or (price["status"] == "observed")
                    != (price["finishError"] is not None)
                ):
                    problems.append([rid, price["lap"], "invalid frozen forecast"])
            for pit in review.get("pits", []):
                if pit["estimated"] is not None:
                    problems.append(
                        [rid, pit["lap"], "historical prediction in blind replay"]
                    )
                if pit["movingMs"] is not None and pit["laneMs"] != sum(
                    pit[k] for k in ("beforeMs", "serviceMs", "afterMs", "movingMs")
                ):
                    problems.append([rid, pit["lap"], "inconsistent lane duration"])
        check_delivery(row, problems, delivery)
        for snapshot in (*row["lapStats"], *row["commits"]):
            c = snapshot.get("comparison") or {}
            if ("expected" in c or "rankModel" in c) and not valid_expectation(c):
                problems.append([rid, snapshot["t"], "inconsistent expected rank"])
        commits = row["commits"]
        for a, b in pairwise(commits):
            if b["revision"] <= a["revision"]:
                problems.append([rid, b["t"], "revision not increasing"])
            if (
                a["epoch"] == b["epoch"]
                and not (a["served"] or b["served"])
                and b["t"] - a["t"] < 4050
                and a["stops"] != b["stops"]
            ):
                rapid.append([rid, b["lap"], b["t"] - a["t"], a["reason"], b["reason"]])
        for d in commits:
            costs = d.get("metrics") or {}
            if (
                costs.get("costs")
                and sum(costs["costs"].values()) != costs["remainingMs"]
            ):
                problems.append([rid, d["t"], "inconsistent total"])
            if d["served"]:
                if d["stops"] != d["was"]:
                    problems.append([rid, d["t"], "checkpoint changed schedule"])
                continue
            calls[d["reason"]] += 1
            if (
                (d.get("entry") or {}).get("late")
                and d["stops"]
                and d["stops"][0]["lap"] == d["lap"]
                and d["stops"][:1] != (d.get("was") or [])[:1]
            ):
                problems.append([rid, d["t"], "late instruction"])
            if d["reason"] in ("position_gain", "cover", "overcut"):
                c = d.get("comparison") or {}
                if (
                    not supported_attack(c)
                    or c["attackStops"] != d["stops"]
                ):
                    problems.append([rid, d["t"], "unsupported attack"])
            if d["reason"] in ("cover", "overcut") and not (
                d.get("condition") or {}
            ).get("observed"):
                problems.append([rid, d["t"], "untriggered response"])
        for lap in row["lapStats"]:
            if lap.get("candidates"):
                candidates.append(lap["candidates"]["generated"])
            if lap.get("heldBecause"):
                holds[lap["heldBecause"]] += 1
            if lap.get("condition"):
                confirmed[lap["condition"].get("state", "seen")] += 1
            if lap.get("shadow"):
                shadow["different" if lap["shadow"]["different"] else "same"] += 1
    for tag, ref in references.items():
        if set(ref) != set(trial):
            problems.append([tag, "different set of recordings"])
    if fail_on_rapid and rapid:
        # Flag for review only. This never delays an urgent live instruction.
        problems.append(["rapid plan changes need review", len(rapid)])
    if not trial:
        problems.append(["no recordings"])
    comparisons = {k: paired(data, trial) for k, data in references.items()}
    for tag, result in comparisons.items():
        if result.get("status") == "not_scored" and any(
            r.get("protocol") == "blind-400ms-v1"
            or "excludedSeeds" in r
            and "protocol" not in r
            for r in references[tag].values()
        ):
            problems.append([tag, result["reason"]])
    return {
        "files": len(trial),
        "issues": problems,
        "rapid": rapid,
        "decisions": dict(calls),
        "holds": dict(holds),
        "conditional": dict(confirmed),
        "shadow": dict(shadow),
        "delivery": dict(delivery),
        "firstFrameSearches": len(candidates),
        "maxOptions": max(candidates, default=0),
        "paired": comparisons,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("trial", type=Path)
    parser.add_argument("references", type=Path, nargs="+")
    parser.add_argument(
        "--fail-on-rapid", action="store_true",
        help="Require review if two unserved schedules change less than 4050 ms apart.",
    )
    args = parser.parse_args()
    result = verify(
        read(args.trial), {p.name: read(p) for p in args.references},
        fail_on_rapid=args.fail_on_rapid,
    )
    (args.trial / "integrity.json").write_text(
        json.dumps(result, indent=2), encoding="utf8"
    )
    print(result)
    if result["issues"]:
        raise SystemExit(1)
