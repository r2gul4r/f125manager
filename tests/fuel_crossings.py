"""Score same-surface burn forecasts against subsequent clean line crossings."""

import argparse
import json
from pathlib import Path

from fuel_scores import errors, retained_laps

import f125_core


def compare(row, library):
    """Prices were recorded before crossing the finish line. No lookahead in planning."""
    selected = retained_laps(row)
    if not selected:
        return []
    replay = f125_core.Replay(library / row["id"])
    observed = {}
    forecasts = []
    for price in sorted(selected, key=lambda p: p["t"]):
        raw = replay.advance(price["t"])
        player = next((c for c in raw["cars"] if c["slot"] == raw["player"]), {})
        if (
            raw.get("timingFrame") != price["tick"]
            or raw.get("epoch") != price["epoch"]
            or player.get("lap") != price["lap"]
        ):
            raise ValueError(f"Timing mismatch {row['id']} at {price['t']}")
        for n, surface, kg in player.get("completedFuel", ()):
            if n < price["lap"]:
                observed[n] = (surface, kg)
        p = price.get("fuel") or {}
        samples = p.get("fuelSamples") or []
        if not samples or not p.get("fuelRemainingLaps"):
            continue
        # Only forecasts near the start of that lap can be compared with
        # the full measured burn. Exclude mid-lap joins after a rewind.
        if abs(price["left"] - p["fuelRemainingLaps"]) > 0.03:
            continue
        forecasts.append((price, samples[0]))
    pairs = []
    for price, rate in forecasts:
        n = price["lap"]
        if n not in observed or observed[n][0] != rate["surface"]:
            continue
        kg = observed[n][1]
        pairs.append(
            {
                "id": row["id"],
                "uid": row["uid"],
                "lap": n,
                "actual": kg,
                "rate": rate["kgLap"],
                "error": rate["kgLap"] - kg,
                "fp": price["fpRate"] - kg if price["fpRate"] else None,
            }
        )
    return pairs


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    parser.add_argument("--library", type=Path, default=Path("data/recordings"))
    args = parser.parse_args()
    rows = []
    for p in sorted(args.run.glob("[0-9]*-*.json")):
        snapshot = json.loads(p.read_bytes())
        if snapshot.get("lapStats"):
            rows.extend(compare(snapshot, args.library))
    matched = [p for p in rows if p["fp"] is not None]
    summary = {
        "races": len({r["uid"] for r in rows}),
        "all": errors([r["error"] for r in rows]),
        "pairedRaces": len({r["uid"] for r in matched}),
        "fp": errors([r["fp"] for r in matched]),
        "trial": errors([r["error"] for r in matched]),
    }
    (args.run / "crossings.json").write_text(
        json.dumps({"summary": summary, "rows": rows}, indent=2), encoding="utf8"
    )
    print(summary)
