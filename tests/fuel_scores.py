"""Compare branch-local estimates with the first fresh status at race finish."""

import argparse
import json
from pathlib import Path
from statistics import mean, median


def errors(pairs):
    return {
        "n": len(pairs),
        "maeKg": round(mean(map(abs, pairs)), 4) if pairs else None,
        "medianAbsKg": round(median(map(abs, pairs)), 4) if pairs else None,
        "biasKg": round(mean(pairs), 4) if pairs else None,
    }


def retained_laps(row):
    """At most one price per numbered lap on the surviving timeline.

    Reconcile old-epoch snapshots only when every later rewind is accounted
    for. Do not import a new price from a superseded portion of a lap.
    """
    limits = row.get("rewindLimits", [])
    accepted = {}
    for r in row["lapStats"]:
        hops = row["finalEpoch"] - r["epoch"]
        if hops < 0 or hops > len(limits):
            continue
        if hops:
            tick = r.get("tick")
            if tick is None or any(tick > target for _, target in limits[-hops:]):
                continue
        accepted.setdefault(r["lap"], r)
    return list(accepted.values())


def score(rows, *, retained=False):
    result = []
    for row in rows:
        official = row.get("official") or {}
        finish = row.get("finishFuelKg")
        if (
            finish is None
            or official.get("status") != 3
            or official.get("laps") != row.get("totalLaps")
        ):
            continue
        stats = (
            retained_laps(row)
            if retained
            else [r for r in row["lapStats"] if r["epoch"] == row["finalEpoch"]]
        )
        # Post-hoc slices only. No future flag is available to a live decision.
        neutral_laps = [x["lap"] for x in stats if x.get("flag") in ("SC", "VSC")]
        for r in stats:
            p = r.get("fuel") or {}
            left = p.get("fuelRemainingLaps")
            estimate = p.get("fuelBalanceKg")
            mass, fp_rate, margin = (
                r.get("tank"),
                r.get("fpRate"),
                r.get("fuelMarginLaps"),
            )
            if estimate is None or mass is None or not left:
                continue
            result.append(
                {
                    "id": row["id"],
                    "uid": row["uid"],
                    "lap": r["lap"],
                    "left": left,
                    "source": p["fuelSource"],
                    "neutralSeenAhead": any(n >= r["lap"] for n in neutral_laps),
                    "observedKg": finish,
                    "tankKg": mass,
                    "measuredBurnKg": round(mass - finish, 4),
                    "forecastBurnKg": p["burnKg"],
                    "estimatedKg": estimate,
                    "error": estimate - finish,
                    "fp": mass - left * fp_rate - finish if fp_rate else None,
                    "car": mass * margin / (left + margin) - finish
                    if margin is not None and left + margin > 0
                    else None,
                }
            )
    groups = {}
    for name, subset in (
        ("all", result),
        ("neutral_seen", [r for r in result if r["neutralSeenAhead"]]),
        ("none_seen", [r for r in result if not r["neutralSeenAhead"]]),
        (
            "race_laps",
            [r for r in result if r["source"] in ("Race laps", "Race + sim")],
        ),
        ("ten_or_more_left", [r for r in result if r["left"] >= 10]),
        ("under_five_left", [r for r in result if r["left"] < 5]),
    ):

        def paired(data, field):
            common = [r for r in data if r[field] is not None]
            return {
                "races": len({r["uid"] for r in common}),
                "reference": errors([r[field] for r in common]),
                "trial": errors([r["error"] for r in common]),
            }

        groups[name] = {
            "races": len({r["uid"] for r in subset}),
            "errors": errors([r["error"] for r in subset]),
            "fp": paired(subset, "fp"),
            "car": paired(subset, "car"),
        }
    return {"groups": groups, "rows": result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    rows = [
        json.loads(file.read_bytes()) for file in sorted(args.run.glob("[0-9]*-*.json"))
    ]
    scores = score(rows)
    scores["surviving"] = score(rows, retained=True)
    (args.run / "fuel.json").write_text(json.dumps(scores, indent=2), encoding="utf-8")
    print(scores["groups"]["all"])
