"""Paired strategy/stop-count checks after the live model has finished replay.

python tests/rival_policy_scores.py BASE TRIAL [--truth PATH] [--rejoin]
Truth is restricted to the separate, post-run scoring of reactions at actual pits.
"""

import argparse
import json
from collections import Counter
from pathlib import Path

import extension_scores
import reaction_scores
import strategy_evaluation as ev
import strategy_scores as scores


def files(path):
    return sorted(path.glob("[0-9]*-*.json"))


def read(path):
    # Avoid retaining two libraries of all the tick-by-tick rejoin quotes.
    batch = {}
    for f in files(path):
        r = json.loads(f.read_bytes())
        if r["id"] != f.stem or f.stem in batch:
            raise ValueError(f"Unexpected recording identity: {f}")
        batch[f.stem] = {
            k: r[k]
            for k in (
                "manifest",
                "ticks",
                "protocol",
                "errors",
                "model",
                "durationMs",
                "excludedSeeds",
                "finalEpoch",
                "rewindLimits",
                "uid",
                "kind",
                "track",
                "official",
                "rivals",
                "alerts",
                "mfdRequests",
                "radioLinks",
            )
        }
        batch[f.stem]["calls"] = [
            [event[k] for k in ("epoch", "t", "lap", "stops", "reason", "served")]
            for event in r["commits"]
        ]
    return batch


def paired_metrics(pairs):
    def measure(group, score, *, higher=False, interval=False):
        rows = [
            {"uid": b["uid"], "base": score(a), "trial": score(b)} for a, b in group
        ]
        return ev.aggregate(rows, higher=higher, interval=interval)

    done = [(a, b) for a, b in pairs if b["total"] is not None]
    pits = [(a, b) for a, b in pairs if b["actual"] is not None]
    result = {
        "rows": len(pairs),
        "countLoss": measure(done, ev.count_loss, interval=True),
        "withinOnePct": measure(
            pits,
            lambda r: (
                100 * int(r["at"] is not None and abs(r["at"] - r["actual"]) <= 1)
            ),
            higher=True,
            interval=True,
        ),
        "exactPct": measure(
            pits, lambda r: 100 * int(r["at"] == r["actual"]), higher=True
        ),
        "noMoreLoss": measure(
            pairs, lambda r: (r["noMore"] / 100 - (r["actual"] is None)) ** 2
        ),
        "falseFinish": [sum(p[i]["at"] is None for p in pits) for i in [0, 1]],
        "falseAdditional": [
            sum(p[i]["at"] is not None and p[i]["actual"] is None for p in pairs)
            for i in [0, 1]
        ],
    }
    for name, n in (("all", None), ("zero", 0), ("one", 1), ("two", 2)):
        group = [(a, b) for a, b in done if n is None or b["total"] == n]
        result[name + "HitPct"] = measure(
            group, lambda r: 100 * int(r["count"] == r["total"]), higher=True
        )
    for i, h in enumerate((1, 3, 5)):
        result[f"brier{h}"] = measure(
            pairs,
            lambda r, index=i, horizon=h: (
                (r["prob"][index] / 100 - scores.event(r, horizon)) ** 2
            ),
        )
    return result


def compare(a, b):
    if scores.protocols(a, b) != "blind-400ms-v1":
        raise ValueError("Use blind 400 ms replays")
    if any(a[k]["official"] != b[k]["official"] for k in b):
        raise ValueError("Official results differ")
    left, right = scores.observed_cases(a), scores.observed_cases(b)
    pairs = []
    for key in sorted(left.keys() & right.keys()):
        before, after = left[key], right[key]
        if any(
            before[k] != after[k]
            for k in (
                "uid",
                "track",
                "actual",
                "total",
                "tyre",
                "prior",
                "weather",
                "safety",
            )
        ):
            raise ValueError(f"Observation mismatch at {key}")
        pairs.append((before, after))
    result = {
        "use": "development replay only",
        "baseOnly": len(left) - len(pairs),
        "trialOnly": len(right) - len(pairs),
        "files": len(a),
        "ticks": sum(x["ticks"] for x in a.values()),
        "changed": {
            k: [f for f in sorted(b) if b[f][k] != a[f][k]]
            for k in ("calls", "alerts", "radioLinks", "mfdRequests")
        },
    }
    groups = {
        "all": pairs,
        "withoutInvestigatedTracks": [
            p for p in pairs if p[1]["track"] not in (17, 19)
        ],
        "firstStint": [p for p in pairs if not p[1]["prior"]],
        "afterStop": [p for p in pairs if p[1]["prior"]],
        "austria": [p for p in pairs if p[1]["track"] == 17],
        "mexico": [p for p in pairs if p[1]["track"] == 19],
    }
    result["metrics"] = {k: paired_metrics(group) for k, group in groups.items()}
    return result


def adjacent_control(paths, our_lap):
    """One lap either side of normal. Preserve the number of distinct guesses.

    Like the extension control this is a scoring heuristic. It has no knowledge
    of the outcome or of tyre availability. A driver running to the flag
    has no scheduled lap to bring forward.
    """
    choices = extension_scores.control(paths, our_lap)
    planned, early = paths[0], paths[3]
    if planned is not None and early is not None and our_lap < early < planned:
        choices.remove(early)
        choices.add(planned - 1)
    if len(choices) != len(set(paths)):
        raise ValueError("Adjacent control width mismatch")
    return choices


def compare_actors(base, trial, out):
    """Count audience changes. Score only matching observations, even if forecasts differ."""
    a, b = [
        extension_scores.actor_rows(directory / "rejoin/reaction")
        for directory in (base, trial)
    ]
    rows = []
    changed_gaps = 0
    for key in sorted(a.keys() & b.keys()):
        old, new = a[key], b[key]
        # Field::choices projects both cars to the end of this lap. Its
        # gap can change with pace even on the very same telemetry tick.
        # Match the input history and the observed outcome instead.
        if any(
            old[k] != new[k]
            for k in (
                "status",
                "ageMs",
                "actual",
                "action",
                "epoch",
                "tick",
                "prior",
                "tyre",
                "lap",
                "uid",
                "track",
            )
        ):
            raise ValueError(f"Mismatched actor at {key}")
        changed_gaps += int(old["gapMs"]) != int(new["gapMs"])
        if new["status"] != "scored":
            continue
        before, after = json.loads(old["paths"]), json.loads(new["paths"])
        actual = int(new["actual"]) if new["actual"] else None
        control = extension_scores.control(after, int(new["lap"]))
        rows.append(
            {
                **{
                    k: new[k]
                    for k in ("id", "uid", "track", "entryMs", "lap", "slot", "action")
                },
                "horizonMs": int(new["horizonMs"]),
                "baseProjectedGapMs": int(old["gapMs"]),
                "trialProjectedGapMs": int(new["gapMs"]),
                "actual": actual,
                "before": before,
                "after": after,
                "baseWidth": len(set(before)),
                "trialWidth": len(set(after)),
                "baseExact": before[0] == actual,
                "trialExact": after[0] == actual,
                "baseHit": actual in before,
                "trialHit": actual in after,
                "simple": actual in control,
                "adjacent": actual in adjacent_control(after, int(new["lap"])),
            }
        )
    if rows:
        ev.table(out, rows)
    summary = {
        "baseOnly": len(a.keys() - b.keys()),
        "trialOnly": len(b.keys() - a.keys()),
        "common": len(a.keys() & b.keys()),
        "changedProjectedGap": changed_gaps,
    }
    for horizon in (0, 5000, 10000):
        group = [r for r in rows if r["horizonMs"] == horizon]
        delta = Counter()
        for r in group:
            delta[r["uid"]] += int(r["trialHit"]) - int(r["baseHit"])
        summary[str(horizon)] = {
            "n": len(group),
            "visits": len({(r["id"], r["entryMs"]) for r in group}),
            "sessions": len(delta),
            "improved": sum(x > 0 for x in delta.values()),
            "worsened": sum(x < 0 for x in delta.values()),
            **{
                k: sum(r[k] for r in group)
                for k in (
                    "baseWidth",
                    "trialWidth",
                    "baseExact",
                    "trialExact",
                    "baseHit",
                    "trialHit",
                    "simple",
                    "adjacent",
                )
            },
            "gains": sum(r["trialHit"] and not r["baseHit"] for r in group),
            "losses": sum(r["baseHit"] and not r["trialHit"] for r in group),
            "sameWidth": sum(r["baseWidth"] == r["trialWidth"] for r in group),
            "withinFixedWidth": {
                k: sum(r[k] for r in group if r["baseWidth"] == r["trialWidth"])
                for k in ("baseHit", "trialHit", "simple", "adjacent")
            },
        }
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("trial", type=Path)
    parser.add_argument("--truth", type=Path)
    parser.add_argument("--rejoin", action="store_true")
    args = parser.parse_args()
    root = reaction_scores.ROOT / "data/recordings"
    result = compare(read(args.base), read(args.trial))
    print("count", result["metrics"]["all"]["countLoss"], flush=True)
    label = "policy-" + args.base.name
    truth = json.loads(args.truth.read_bytes()) if args.truth else None
    for directory in (args.base, args.trial):
        reaction_scores.report(
            (json.loads(f.read_bytes()) for f in files(directory)),
            root,
            directory / "rejoin/reaction",
            outcomes=truth,
        )
    result["actors"] = compare_actors(
        args.base, args.trial, args.trial / (label + ".csv")
    )
    (args.trial / (label + ".json")).write_text(
        json.dumps(result, indent=2), encoding="utf8"
    )
    print("actors", result["actors"]["0"], flush=True)
    print("changed", result["changed"], flush=True)
    if args.rejoin:
        import delay_scores
        import exit_scores
        import rejoin_scores

        runs = [json.loads(f.read_bytes()) for f in files(args.trial)]
        dest = args.trial / "rejoin"
        meta = {k: result[k] for k in ("files", "ticks", "use")}
        rejoin_scores.report(runs, dest, meta)
        delay_scores.report(runs, root, dest / "delay", meta)
        exit_scores.report(runs, root, dest / "exit", meta)


if __name__ == "__main__":
    main()
