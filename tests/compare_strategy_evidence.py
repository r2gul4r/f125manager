"""Compare two offline runs without pairing different laps, branches or schedules."""

import argparse
import csv
import json
from collections import Counter
from pathlib import Path
from statistics import mean, median


def read(folder, name):
    with (folder / f"{name}.csv").open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def paired(before, after, name, fields):
    def index(folder):
        rows = read(folder, name)
        result = {
            tuple(r[k] for k in ("recording", "uid", "track", *fields)): r for r in rows
        }
        if not rows or len(result) != len(rows):
            raise ValueError(f"{name} has no rows or ambiguous pair keys")
        return result

    old, new = index(before), index(after)
    if old.keys() != new.keys():
        raise ValueError(
            f"{name} has {len(old.keys() ^ new.keys())} unmatched observations"
        )
    return [(old[k], new[k]) for k in old]


def score(pairs, suffix, *, worst=False):
    pred = "predicted" + suffix
    actual = "observed" + suffix
    errors = []
    tracks = Counter()
    for a, b in pairs:
        # The calibration script records the maximum absolute error across all
        # comparable rivals at a horizon. The driver attaining it can change.
        if not worst and a[actual] != b[actual]:
            raise ValueError(f"{actual} changed for {a['recording']}")
        if not all(r[actual] and r[pred] for r in (a, b)):
            continue
        x, y = (abs(int(r[pred]) - int(r[actual])) for r in (a, b))
        errors.append((x, y))
        tracks[b["track"]] += y - x
    left, right = zip(*errors, strict=True)
    return {
        "paired": len(errors),
        "mae": [round(mean(x), 4) for x in (left, right)],
        "median": [median(x) for x in (left, right)],
        "correct": [left.count(0), right.count(0)],
        "better": sum(x > y for x, y in errors),
        "worse": sum(x < y for x, y in errors),
        "track_delta_sum": dict(sorted(tracks.items())),
    }


def compare(before, after):
    samples = paired(before, after, "samples", ("ms", "epoch", "lap", "position"))
    compare_fields = ["schedule", "kind", "accepted_call", "holding", "new_radio_call"]
    changes = {k: sum(a[k] != b[k] for a, b in samples) for k in compare_fields}
    with (after / "changes.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        keys = ["recording", "track", "ms", "epoch", "lap", "position"]
        writer.writerow(
            [*keys, *(f"{side}_{k}" for k in compare_fields for side in ("old", "new"))]
        )
        for a, b in samples:
            if any(a[k] != b[k] for k in compare_fields):
                writer.writerow(
                    [
                        *(b[k] for k in keys),
                        *(r[k] for k in compare_fields for r in (a, b)),
                    ]
                )
    recordings = paired(before, after, "recordings", ("session_type",))
    checkpoint = ("lap", "originMs", "horizon", "executedStops")
    gaps = paired(before, after, "measured-errors", (*checkpoint, "conditions"))
    finishes = paired(before, after, "matched-finishes", checkpoint)
    pits = paired(
        before,
        after,
        "matched-pits",
        ("lap", "originMs", "entryMs", "exitMs", "conditions"),
    )
    same = [(a, b) for a, b in gaps if a["rival"] == b["rival"]]
    return {
        "recordings": len(recordings),
        "rejected": sum(int(r["rejected"]) for _, r in recordings),
        "confirmed_duels": len(
            {
                (r["recording"], r["epoch"], *duel)
                for _, r in samples
                for duel in json.loads(r["duels"])
            }
        ),
        "sensor_exclusions": len(
            {
                (r["recording"], r["epoch"], *entry)
                for _, r in samples
                for entry in json.loads(r["atypical"])
            }
        ),
        "matched_traffic_frames": sum(bool(r["pass_delay_ms"]) for _, r in samples),
        "tracks": len({b["track"] for _, b in samples}),
        "recommendations": sum(bool(b["recommended"]) for _, b in samples),
        "checkpoints": len(samples),
        "changed": changes,
        "announcement_counts": [
            sum(r[i]["new_radio_call"] == "True" for r in samples) for i in (0, 1)
        ],
        "accepted_plan_samples": sum(bool(b["accepted_decision"]) for _, b in samples),
        "gap_worst_ms": score(gaps, "Ms", worst=True),
        "gap_same_rival_ms": score(same, "Ms"),
        "finish_sessions": len({r["uid"] for _, r in finishes}),
        "finish_position": score(finishes, "Position"),
        "finish_ms": score(finishes, "Ms"),
        "pit_position": score(pits, "Position"),
        "pit_loss_ms": score(pits, "LossMs"),
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("before", type=Path)
    cli.add_argument("after", type=Path)
    cli.add_argument("--native", type=Path, help="Frozen ID 8 audit of the same files")
    args = cli.parse_args()
    result = compare(args.before, args.after)
    if args.native:
        source = json.loads(args.native.read_bytes())["results"]
        recorded = {r["recording"]: r for r in read(args.after, "recordings")}
        if recorded.keys() != {r["recording"] for r in source}:
            raise ValueError("Recording sets differ")
        finished = [r for r in source if r["match"] is not None]
        matches = sum(
            recorded[r["recording"]]["classification"] == str(r["official"]["position"])
            for r in finished
        )
        if matches != len(finished) or not finished:
            raise ValueError("Official race result missing or changed")
        result["matched_classifications"] = matches
    (args.after / "comparison.json").write_text(
        json.dumps(result, indent=2), encoding="utf-8"
    )
    print(result["checkpoints"], result["changed"])
