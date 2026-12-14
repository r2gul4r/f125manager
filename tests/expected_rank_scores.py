"""Counterfactual and observed comparisons for a completed 400 ms replay.

Join after both engines have stopped. Only score a different plan if both
paths were priced on the very same raw tick. Weight each session once.
"""

import argparse
import json
from collections import Counter
from math import isclose
from pathlib import Path
from statistics import mean

import strategy_evaluation as evaluation
import strategy_scores
from strategy_integrity import valid_expectation

ELECTIVE = ("position_gain", "cover", "overcut")


def schedules_at(run):
    """Use a committed call at that instant, otherwise a verified active plan.

    Do not infer an earlier schedule from a later commit, nor extend a
    decision across a flashback or into another file with the same UID.
    """
    by_time = {
        (r["epoch"], r["lap"], r["t"]): (evaluation.schedule(r["strategy"]), "hold")
        for r in run["lapStats"]
        if evaluation.eligible(r)
    }
    active = {c["revision"] for c in (run.get("review") or {}).get("changes", [])}
    for c in run["commits"]:
        key = (c["epoch"], c["lap"], c["t"])
        if c["revision"] in active:
            by_time[key] = evaluation.schedule(c["stops"]), c["reason"] or "checkpoint"
        else:
            by_time.pop(key, None)
    return by_time


def common_prices(a, b):
    """Only a common instant with a change by at least one engine is a decision."""
    old, new = schedules_at(a), schedules_at(b)
    for book in b.get("rankBooks", []):
        k = book["epoch"], book["lap"], book["t"]
        if (
            k not in old
            or k not in new
            or evaluation.branch_status(book, b) not in ("final", "retained")
        ):
            continue
        first, reason = old[k]
        second, action = new[k]
        if {reason, action} <= {"hold", "checkpoint"}:
            continue
        x, y = (book["prices"].get(p) for p in (first, second))
        yield {
            "id": b["id"],
            "uid": b["uid"],
            "track": b["track"],
            "epoch": k[0],
            "lap": k[1],
            "t": k[2],
            "baseAction": reason,
            "trialAction": action,
            "basePlan": first,
            "trialPlan": second,
            "base": x[0] if x else None,
            "trial": y[0] if y else None,
            "estimatedGain": round(x[0] - y[0], 6) if x and y else None,
            "different": first != second,
            "basis": "simulation_only",
        }


def call_prices(run):
    calls = {d["revision"]: d for d in evaluation.decisions(run)}
    for c in run["commits"]:
        if c["served"]:
            continue
        status = calls[c["revision"]]
        comp = c.get("comparison") or {}
        ev = comp.get("expected")
        rank = ((c.get("metrics") or {}).get("expectation") or {}).get("rank")
        elective = c["reason"] in ELECTIVE
        if elective and not (
            ev
            and comp.get("change")
            and comp.get("holdStops") == c["was"]
            and comp.get("attackStops") == c["stops"]
            and valid_expectation(comp)
        ):
            raise ValueError(f"Unverified voluntary change {run['id']} {c['revision']}")
        # Unavailable/expired paths have no credible hold price. In forced
        # repairs a different recovery anchor is only a policy diagnostic.
        comparable = bool(
            ev
            and comp.get("change")
            and c["reason"] != "initial"
            and comp.get("holdStops") == c["was"]
            and comp.get("attackStops") == c["stops"]
            and all(s["lap"] >= c["lap"] for s in (c["was"] or []))
        )
        if comparable and not isclose(rank, ev["attackRank"], abs_tol=1e-8):
            raise ValueError("Projected rank differs from the published plan")
        yield dict(
            id=run["id"],
            uid=run["uid"],
            track=run["track"],
            epoch=c["epoch"],
            t=c["t"],
            lap=c["lap"],
            revision=c["revision"],
            reason=c["reason"],
            active=status["active"],
            previous=status["hold"],
            plan=status["plan"],
            previousStatus=status["holdStatus"],
            planStatus=status["planStatus"],
            actual=(run.get("outcome") or {}).get("rank"),
            elective=elective,
            comparable=comparable,
            selectedExpectedRank=rank,
            marginMs=comp.get("thresholdMs") if comparable else None,
            priorCentral=c["hold"],
            selectedCentral=c["after"],
            **{
                name: ev.get(name) if comparable else None
                for name in (
                    "holdRank",
                    "attackRank",
                    "gain",
                    "gainAfterError",
                    "samplingResolution",
                    "samplingGuard",
                    "gainProbability",
                    "sameProbability",
                    "lossProbability",
                    "placesWon",
                    "placesLost",
                    "timeGainMs",
                )
            },
        )


def first_prices(rows):
    # Select before filtering for a gain, an outcome or a different plan.
    used = set()
    for r in rows:
        key = r["uid"], r["lap"]
        if key not in used:
            used.add(key)
            yield r


def movement(rows, left="holdRank", right="attackRank"):
    scored = [dict(r, base=r[left], trial=r[right]) for r in rows]
    report = evaluation.aggregate(scored, interval=True)
    report["expectedGain"] = (
        round(report["base"] - report["trial"], 5) if scored else None
    )
    return report


def split_gains(rows):
    """Show ties, negative decisions and sensitivity to the best session."""
    gains = [r["estimatedGain"] for r in rows]
    uids = evaluation.group_by(rows, "uid")
    by_session = [mean(r["estimatedGain"] for r in g) for g in uids.values()]
    return {
        "better": sum(g > 0 for g in gains),
        "same": sum(g == 0 for g in gains),
        "worse": sum(g < 0 for g in gains),
        "withoutBestSession": round(mean(sorted(by_session)[:-1]), 5)
        if len(by_session) > 1
        else None,
    }


def track_scores(recordings, priced, observed):
    """Keep unscored circuits in the table. A missing price is not zero gain."""
    mapping = Path(__file__).resolve().parents[1] / "assets/game-circuits/tracks.json"
    tracks = json.loads(mapping.read_bytes()) if mapping.is_file() else {}
    groups = evaluation.group_by(recordings, "track")
    for track, runs in sorted(groups.items(), key=lambda v: (v[0] is None, v[0])):
        selected = [r for r in priced if r["track"] == track]
        changed = [r for r in selected if r["different"]]
        estimates = movement(changed, "base", "trial")
        scored = evaluation.aggregate([r for r in observed if r["track"] == track])
        yield {
            "trackId": track,
            "track": tracks.get(str(track), {}).get("id"),
            "recordings": len(runs),
            "raceRecordings": sum(r["race"] for r in runs),
            "decisionChangedRecordings": sum(r["decision"] for r in runs),
            "scheduleChangedRecordings": sum(r["changed"] for r in runs),
            "matchedPrices": len(selected),
            "differentPrices": len(changed),
            "differentSessions": estimates["groups"],
            "modelBaseRank": estimates["base"],
            "modelTrialRank": estimates["trial"],
            "modelGain": estimates["expectedGain"],
            **split_gains(changed),
            "observedRows": scored["rows"],
            "observedSessions": scored["groups"],
            "baseMAE": scored["base"],
            "trialMAE": scored["trial"],
        }


def observed_forecasts(a, b, seen):
    estimates = evaluation.entries(b)
    for case in evaluation.prices({a["id"]: a}, {b["id"]: b}):
        k = case["uid"], case["lap"]
        if not case["firstPair"] or k in seen:
            continue
        seen.add(k)
        if not case["scoredPair"]:
            continue
        expected = estimates[case["t"], case["epoch"], case["lap"]].get("expectedRank")
        if expected is None:
            continue
        actual = case["officialFinish"]
        yield {
            "id": b["id"],
            "uid": k[0],
            "lap": k[1],
            "track": b["track"],
            "t": case["t"],
            "schedule": case["basePlan"],
            "prePit": case["nextLap"] is not None,
            "actual": actual,
            "baselineCentral": case["baseRank"],
            "trialExpected": expected,
            "base": abs(case["baseRank"] - actual),
            "trial": abs(expected - actual),
        }


def describe_calls(rows):
    ev = [r for r in rows if r["comparable"]]
    report = movement(ev)
    return {
        "calls": len(rows),
        "paired": report,
        "holdPathObserved": sum(r["previousStatus"] == "observed" for r in ev),
        "newPathObserved": sum(r["planStatus"] == "observed" for r in ev),
        "bothObserved": sum(
            r["planStatus"] == r["previousStatus"] == "observed" for r in ev
        ),
        "meanPerCall": {
            key: round(mean(r[key] for r in ev if r[key] is not None), 5)
            if any(r[key] is not None for r in ev)
            else None
            for key in (
                "gain",
                "gainProbability",
                "sameProbability",
                "lossProbability",
                "gainAfterError",
            )
        },
    }


def commands(run, *, include_metadata):
    fields = (
        ("epoch", "t", "lap", "stops", "reason", "served")
        if include_metadata
        else ("lap", "stops")
    )
    return [
        tuple(c[k] for k in fields)
        for c in run["commits"]
        if include_metadata or not c["served"]
    ]


def score(base, trial):
    files = sorted(trial.glob("[0-9]*-*.json"))
    if not files or [p.name for p in files] != sorted(
        p.name for p in base.glob("[0-9]*-*.json")
    ):
        raise ValueError("Different replay libraries")
    before, after = [
        json.loads((path / "summary.json").read_bytes()) for path in (base, trial)
    ]
    calls, joined, observations, recordings = [], [], [], []
    seen = set()
    activity = Counter()
    for p in files:
        a, b = json.loads((base / p.name).read_bytes()), json.loads(p.read_bytes())
        if (
            a["id"] != p.stem
            or b["id"] != p.stem
            or a["model"] != before["model"]
            or b["model"] != after["model"]
            or strategy_scores.protocols({p.stem: a}, {p.stem: b}) != "blind-400ms-v1"
        ):
            raise ValueError("Unmatched input or changed model")
        recordings.append(
            {
                "track": b["track"],
                "race": b["kind"] in (15, 16, 17, 19, 20),
                "changed": commands(a, include_metadata=False)
                != commands(b, include_metadata=False),
                "decision": commands(a, include_metadata=True)
                != commands(b, include_metadata=True),
            }
        )
        calls.extend(call_prices(b))
        joined.extend(common_prices(a, b))
        observations.extend(observed_forecasts(a, b, seen))
        for book in b.get("rankBooks", []):
            model = book["model"]
            activity["books"] += 1
            activity["rivalEvidence"] += bool(model["rivalDistributions"])
            activity["serviceEvidence"] += bool(model["serviceSamples"])
            if model["rainWindow"]:
                activity["rain"] += 1
                activity["twoWeatherBranches"] += 0 < model["rainWindow"][3] < 100
    if (
        not activity["books"]
        or len(files) != before["files"]
        or len(files) != after["files"]
    ):
        raise ValueError("Incomplete expected-rank trial")
    pending = [r for r in observations if r["prePit"]]
    active = [r for r in calls if r["active"]]
    voluntary = [r for r in active if r["elective"]]
    first = list(first_prices(joined))
    priced = [r for r in first if r["estimatedGain"] is not None]
    different = [r for r in priced if r["different"]]
    summary = {
        "use": "development_replay_only",
        "baseModel": before["model"],
        "trialModel": after["model"],
        "files": len(files),
        "evidence": dict(activity),
        "allCalls": dict(Counter(r["reason"] for r in calls)),
        "activeCalls": dict(Counter(r["reason"] for r in active)),
        "activeElective": describe_calls(voluntary),
        "activeNeutral": describe_calls(
            [r for r in active if r["reason"] == "neutral_pit"]
        ),
        "firstElectivePerLap": describe_calls(list(first_prices(voluntary))),
        "modelComparison": {
            "sameClockDecisions": len(joined),
            "firstPerLap": len(first),
            "differentPlans": sum(r["different"] for r in first),
            "missingPrice": len(first) - len(priced),
            "allPriced": movement(priced, "base", "trial"),
            "differentPriced": movement(different, "base", "trial"),
            "differentSplit": split_gains(different),
        },
        "sameDrivenSchedule": {
            "maeByRace": evaluation.aggregate(observations, interval=True),
            "prePit": evaluation.aggregate(pending, interval=True),
            "rmseByRace": {
                side: round(
                    mean(
                        mean(r[side] ** 2 for r in group)
                        for group in evaluation.group_by(observations, "uid").values()
                    )
                    ** 0.5,
                    5,
                )
                if observations
                else None
                for side in ("base", "trial")
            },
        },
    }
    for label, table in (
        ("calls", calls),
        ("policies", first),
        ("observed", observations),
        ("circuits", list(track_scores(recordings, priced, observations))),
    ):
        evaluation.table(trial / ("expected-" + label + ".csv"), table)
    (trial / "expected.json").write_text(
        json.dumps(summary, indent=2, allow_nan=False), encoding="utf8"
    )
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("trial", type=Path)
    args = parser.parse_args()
    print(json.dumps(score(args.baseline, args.trial), indent=2))
