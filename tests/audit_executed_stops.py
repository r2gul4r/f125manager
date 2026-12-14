"""Check elapsed time conditional on the stops actually driven, outside live calibration."""

import argparse
import csv
import itertools
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from calibrate_strategy import completed

import f125_core
from demo_strategy import Plan
from live_timing import COMPOUNDS, current_tyre, live_frame


def stopped(car):
    return tuple(
        (n + 1, COMPOUNDS.get(tyre))
        for (n, _), (_, tyre) in itertools.pairwise(car.get("stints", ()))
    )


def check(path):
    meta = json.loads(path.read_bytes())
    if meta.get("sessionType") not in (15, 16, 17, 19, 20):
        return []
    replay = f125_core.Replay(path.parent)
    target = None
    sources = {}
    for ms in [*range(0, replay.duration_ms, 2000), replay.duration_ms]:
        raw = replay.advance(ms)
        car = next(
            (c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), None
        )
        if not car or raw.get("spectating") or str(raw.get("uid")) != str(meta["uid"]):
            continue
        lap = car["lap"]
        end = raw["totalLaps"]
        if car["result"] == 3 and lap == end and completed(car, lap, end) is not None:
            target = raw, car
            continue
        key = raw["epoch"], lap
        if (
            key not in sources
            and 1 < lap < end
            and car["result"] == 2
            and not car["pit"]
            and not raw.get("paused")
            and car.get("tyreSets")
            and car.get("stints")
            and not any(car.get("penalties", ()))
        ):
            sources[key] = (
                ms,
                raw["timingFrame"],
                tuple(raw.get("rewindLimits", ())),
                car["slot"],
            )
    if not target:
        return []
    final, finisher = target
    changed = stopped(finisher)
    if (
        not changed
        or len(changed) != finisher.get("pitStops")
        or any(finisher.get("penalties", ()))
    ):
        return []
    frontier = tuple(final.get("rewindLimits", ()))
    replay = f125_core.Replay(path.parent)
    replay.advance(0)
    out = []
    seen = set()
    for (epoch, lap), (ms, frame, prefix, slot) in sources.items():
        if (
            slot != finisher["slot"]
            or frontier[: len(prefix)] != prefix
            or any(frame > limit for _, limit in frontier[len(prefix) :])
            or lap in seen
        ):
            continue
        actual = tuple(s for s in changed if s[0] >= lap)
        if not actual or any(
            tyre is None or at >= final["totalLaps"] for at, tyre in actual
        ):
            continue
        raw = replay.advance(ms)
        car = next((c for c in raw.get("cars", ()) if c["slot"] == slot), None)
        if (
            not car
            or raw["epoch"] != epoch
            or raw["timingFrame"] != frame
            or stopped(car) != tuple(s for s in changed if s[0] < lap)
        ):
            continue
        # Verify the finished timing history still contains the earlier branch.
        old = [r[0] for r in car.get("history", ())[: lap - 1]]
        if not old or any(t and t != r[0] for t, r in zip(old, finisher["history"])):
            continue
        timed = completed(finisher, lap, final["totalLaps"])
        if timed is None:
            continue
        fitted, _ = current_tyre(car)
        if not fitted:
            continue
        view = live_frame(
            raw,
            accepted_plan=Plan(fitted, actual, {"acceptedLap": lap}),
            defer_policy=True,
        )
        forecast = (view or {}).get("forecast") or {}
        if not forecast.get("acceptedAvailable"):
            continue
        predicted = forecast["acceptedMs"]
        rank = 1 + sum(row[2] < predicted for row in forecast["rankBoundaries"])
        out.append(
            (
                path.parent.name,
                str(meta["uid"]),
                meta["track"],
                lap,
                ms,
                final["totalLaps"] - lap + 1,
                len(actual),
                actual,
                predicted,
                timed - car["currentMs"],
                rank,
                finisher["position"],
            )
        )
        seen.add(lap)
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("library", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    with ProcessPoolExecutor(max_workers=3) as pool:
        matched = {}
        for rows in pool.map(check, sorted(args.library.glob("*/manifest.json"))):
            for row in rows:
                matched.setdefault((row[1], row[3]), row)
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / "executed-stop-finishes.csv").open(
        "w", encoding="utf-8", newline=""
    ) as f:
        w = csv.writer(f)
        w.writerow(
            (
                "recording",
                "uid",
                "track",
                "lap",
                "originMs",
                "horizon",
                "stopCount",
                "executedStops",
                "predictedMs",
                "observedMs",
                "predictedPosition",
                "observedPosition",
            )
        )
        w.writerows(matched.values())
    print(
        f"{len(matched)} pre-stop finish clocks in {len({uid for uid, _ in matched})} sessions"
    )


if __name__ == "__main__":
    main()
