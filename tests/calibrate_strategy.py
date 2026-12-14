"""Measure signed rival gap errors against actual timed laps and pit-exit passages."""

import argparse
import csv
import itertools
import json
import os
import sys
import tempfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
from live_timing import COMPOUNDS, driver_codes, live_frame, pit_comparisons
from strategy_error import HORIZONS, PROFILE, conditions, p75


def completed(car, lap, end):
    if car["lap"] <= end and car["result"] != 3:
        return None
    history = car.get("history", ())[lap - 1 : end]
    if len(history) != end - lap + 1:
        return None

    # The result packet may arrive before the final S3 history update. LapData
    # freezes the completed last lap and resets its clock at the finish line.
    def timed(row):
        return 30000 <= row[0] <= 600000 and len(row[1]) == 3 and all(row[1])

    if (
        car["result"] == 3
        and car["lap"] == end
        and not history[-1][0]
        and 0 <= car["currentMs"] < 2000
        and car.get("distance") is not None
        and 0 <= car["distance"] < 100
        and 30000 <= car["lastMs"] <= 600000
        and len(history[-1][1]) == 3
        and all(history[-1][1][:2])
        and car["lastMs"] > sum(history[-1][1][:2])
    ):
        return (
            sum(row[0] for row in history[:-1]) + car["lastMs"]
            if all(timed(row) for row in history[:-1])
            else None
        )
    if all(timed(row) for row in history):
        return sum(row[0] for row in history)
    return None


def resolve(raw, pending, events, finishes, meta):
    cars = {c["slot"]: c for c in raw.get("cars", ())}
    me = cars.get(raw.get("player"))
    if not me:
        return
    keep = []
    for item in pending:
        (
            lap,
            h,
            context,
            paths,
            rivals,
            visits,
            initial_stints,
            clock,
            flag_paths,
            origin,
        ) = item
        end = lap + h - 1
        if me["lap"] <= end and me["result"] != 3:
            keep.append(item)
            continue
        # Slot identity and stint boundaries come from the same branch as the
        # forecast. A path is eligible only if the driver actually followed it.
        stints = me.get("stints") or []
        switches = list(itertools.pairwise(stints))[initial_stints:]
        actual = tuple(
            (at + 1, COMPOUNDS.get(t))
            for (at, _), (_, t) in switches
            if lap <= at + 1 <= end
        )
        if not stints or int(me.get("pitStops", 0)) - visits != len(switches):
            if me["lap"] <= end + 1:
                keep.append(item)
            continue
        gaps = paths.get(actual)
        mine = completed(me, lap, end)
        if mine is None:
            if me["lap"] <= end + 1:
                keep.append(item)
            continue
        if end == raw["totalLaps"] and actual in flag_paths and me["result"] == 3:
            predicted, rank = flag_paths[actual]
            elapsed = mine - clock
            if elapsed > 0:
                finishes.append(
                    (
                        *meta,
                        lap,
                        h,
                        origin,
                        actual,
                        predicted,
                        elapsed,
                        rank,
                        me["position"],
                    )
                )
        # Net pit loss belongs to an entire visit. A timing line in the middle
        # of that visit cannot validate the complete cost.
        if gaps is None or any(at == end for at, _ in actual):
            continue
        errors = []
        for slot, code, their_clock, initial_margin in rivals:
            rival = cars.get(slot)
            if not rival or code not in gaps or initial_margin is None:
                continue
            if any(n + 1 == end for n, _ in rival.get("stints", ()) if n < 255):
                continue
            elapsed = completed(rival, lap, end)
            if elapsed is not None:
                measured = (elapsed - their_clock) - (mine - clock)
                predicted = initial_margin + gaps[code]
                errors.append((abs(measured - predicted), code, predicted, measured))
        if errors:
            events.append((*meta, context, lap, h, *max(errors), origin, actual))
        elif me["lap"] == end + 1:
            keep.append(item)
    pending[:] = keep


def measure(path):
    meta = json.loads(path.read_bytes())
    replay = f125_core.Replay(path.parent)
    pending, events, finishes, measured_visits = [], [], [], []
    prior = None
    prior_ms = -10000
    scored = set()
    exits = {}
    branch = None
    identity = (
        path.parent.name,
        str(meta["uid"]),
        meta["startedMs"] + meta["durationMs"],
        meta["track"],
    )
    for ms in [*range(0, replay.duration_ms, 2000), replay.duration_ms]:
        raw = replay.advance(ms)
        if raw.get("sessionType") not in (15, 16, 17, 19, 20) or raw.get("spectating"):
            continue
        me = next((c for c in raw.get("cars", ()) if c["slot"] == raw["player"]), None)
        if not me:
            continue
        identity_now = (raw["epoch"], raw["player"])
        if branch != identity_now:
            pending.clear()
            exits.clear()
            prior = None
            branch = identity_now
        lap = me["lap"]
        key = (branch, lap)
        resolve(raw, pending, events, finishes, identity)
        # The post-race classification screen freezes the final timing packet.
        if raw.get("paused"):
            continue
        if (
            me["pit"]
            and prior
            and ms - prior_ms <= 10000
            and raw["player"] == prior["player"]
        ):
            visits = raw.get("replayedVisits", ())
            if (
                visits
                and visits[-1][4] is None
                and visits[-1][3] not in exits
                and prior_ms < visits[-1][3]
                and 0 <= ms - visits[-1][3] <= 2000
            ):
                frame = live_frame(prior)
                forecast = (frame or {}).get("forecast") or {}
                if forecast.get("tyreExits") and frame["lap"] == visits[-1][0]:
                    margins = dict(forecast["tyreExits"][0]["rivalMargins"])
                    before = driver_codes(prior["cars"])
                    player_lap = next(
                        p["lap"] for p in prior["cars"] if p["slot"] == prior["player"]
                    )
                    exits[visits[-1][3]] = (
                        conditions(prior),
                        lap,
                        prior_ms,
                        forecast["tyreExits"][0]["position"],
                        forecast["tyreExits"][0].get("crossoverPosition"),
                        forecast["tyreExits"][0]["lossMs"],
                        {
                            c["slot"]: margins[before[c["slot"]]]
                            for c in prior["cars"]
                            if c["lap"] == player_lap and before[c["slot"]] in margins
                        },
                    )
        for _, _, actual_rank, entry, exit_ms in raw.get("replayedVisits", ()):
            observed = raw.get("exitPassages", {}).get(exit_ms)
            if entry not in exits or exit_ms is None or (observed and observed[-1]):
                continue
            context, at, origin, predicted_rank, crossover, loss, margins = exits.pop(
                entry
            )
            work = next(
                (visit for visit in pit_comparisons(raw) if visit["entryMs"] == entry),
                {},
            )
            if (
                work.get("wingRepair")
                or work.get("safetyChanged")
                or work.get("penalty")
            ):
                continue
            measured_visits.append(
                (
                    *identity,
                    context,
                    at,
                    origin,
                    entry,
                    exit_ms,
                    predicted_rank,
                    actual_rank,
                    loss,
                    work.get("measuredLossMs"),
                    work.get("transitReferences"),
                    crossover,
                )
            )
            if not observed:
                continue
            _, ahead, behind, front, rear, _ = observed
            errors = []
            for slot, delta in (
                (ahead, -front if front is not None else None),
                (behind, rear),
            ):
                if slot in margins and delta is not None:
                    errors.append(
                        (abs(delta - margins[slot]), str(slot), margins[slot], delta)
                    )
            if errors:
                events.append((*identity, context, at, 0, *max(errors), origin, None))
        if me["result"] == 2 and not me["pit"] and key not in scored and lap > 0:
            frame = live_frame(raw, audit_horizons=list(HORIZONS))
            forecast = (frame or {}).get("forecast") or {}
            if forecast.get("auditHorizons"):
                scored.add(key)
                codes = driver_codes(raw["cars"])
                gaps_now = dict(
                    raw.get("forecastGaps")
                    or [(c["position"], c.get("raceGapMs")) for c in raw["cars"]]
                )
                my_gap = gaps_now.get(me["position"])
                rivals = [
                    (
                        c["slot"],
                        codes[c["slot"]],
                        c["currentMs"],
                        gaps_now[c["position"]] - my_gap,
                    )
                    for c in raw["cars"]
                    if c["lap"] == lap
                    and abs(c["position"] - me["position"]) == 1
                    and c["result"] == 2
                    and not c["pit"]
                    and my_gap is not None
                    and gaps_now.get(c["position"]) is not None
                ]
                flag_paths = {
                    tuple((s["lap"], s["tyre"]) for s in p["stops"]): (
                        p["timeLeftMs"],
                        p["scenarioRanks"][2],
                    )
                    for p in forecast["plans"]
                    if not any(me.get("penalties", ()))
                }
                for h in HORIZONS:
                    paths = {}
                    for row in forecast["plans"]:
                        margins = forecast["auditHorizons"][row["id"]].get(h)
                        if margins is None:
                            continue
                        stops = tuple(
                            (s["lap"], s["tyre"])
                            for s in row["stops"]
                            if s["lap"] < lap + h
                        )
                        paths[stops] = {c: m for c, m, _ in margins}
                        paths[()] = {c: stay for c, _, stay in margins}
                    if paths:
                        pending.append(
                            (
                                lap,
                                h,
                                conditions(raw),
                                paths,
                                rivals,
                                me.get("pitStops", 0),
                                len(frame["observedStints"]),
                                me["currentMs"],
                                flag_paths,
                                ms,
                            )
                        )
        if not me["pit"]:
            prior, prior_ms = raw, ms
    return events, finishes, measured_visits


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--install",
        action="store_true",
        help="Install the measured profiles for live use",
    )
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    paths = sorted(args.library.glob("*/manifest.json"))
    with ProcessPoolExecutor(max_workers=3) as pool:
        rows, finishes, stops = [], [], []
        for measured, matched, visits in pool.map(measure, paths):
            rows.extend(measured)
            finishes.extend(matched)
            stops.extend(visits)
    with (args.output / "matched-pits.csv").open(
        "w", newline="", encoding="utf-8"
    ) as f:
        w = csv.writer(f)
        w.writerow(
            (
                "recording",
                "uid",
                "availableMs",
                "track",
                "conditions",
                "lap",
                "originMs",
                "entryMs",
                "exitMs",
                "predictedPosition",
                "observedPosition",
                "predictedLossMs",
                "observedLossMs",
                "referenceCars",
                "crossoverPosition",
            )
        )
        w.writerows(stops)
    with (args.output / "matched-finishes.csv").open(
        "w", newline="", encoding="utf-8"
    ) as f:
        w = csv.writer(f)
        w.writerow(
            (
                "recording",
                "uid",
                "availableMs",
                "track",
                "lap",
                "horizon",
                "originMs",
                "executedStops",
                "predictedMs",
                "observedMs",
                "predictedPosition",
                "observedPosition",
            )
        )
        w.writerows(sorted(set(finishes)))
    # Repeated clips, flashbacks and both neighbours cannot multiply a lap's weight.
    unique = {}
    for r in rows:
        key = (r[1], r[3], r[4], r[5], r[6])
        unique.setdefault(key, r)
    groups = defaultdict(list)
    with (args.output / "measured-errors.csv").open(
        "w", newline="", encoding="utf-8"
    ) as f:
        w = csv.writer(f)
        w.writerow(
            (
                "recording",
                "uid",
                "availableMs",
                "track",
                "conditions",
                "lap",
                "horizon",
                "absoluteMs",
                "rival",
                "predictedMs",
                "observedMs",
                "originMs",
                "executedStops",
            )
        )
        for row in sorted(unique.values()):
            w.writerow(row)
            groups[row[1], row[3], row[4], row[6]].append((row[2], row[7]))
    with (args.output / "strategy-errors-v1.csv").open(
        "w", newline="", encoding="utf-8"
    ) as f:
        w = csv.writer(f)
        w.writerow(
            (
                "uid",
                "availableMs",
                "track",
                "conditions",
                "horizon",
                "samples",
                "errorMs",
                "tailMs",
            )
        )
        for (uid, tr, ctx, h), obs in sorted(groups.items()):
            errors = [v for _, v in obs]
            w.writerow(
                (
                    uid,
                    max(t for t, _ in obs),
                    tr,
                    ctx,
                    h,
                    len(obs),
                    p75(errors),
                    max(errors),
                )
            )
    if args.install and groups:
        with tempfile.NamedTemporaryFile(dir=PROFILE.parent, delete=False) as tmp:
            tmp.write((args.output / "strategy-errors-v1.csv").read_bytes())
        os.replace(tmp.name, PROFILE)
    print(
        f"{len(paths)} archives, {len(unique)} measured observations, {len(groups)} session profiles"
    )


if __name__ == "__main__":
    main()
