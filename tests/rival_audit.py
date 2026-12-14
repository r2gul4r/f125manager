"""Offline paired rival backtest. Capture forecasts before joining later SessionHistory."""

import argparse
import csv
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from statistics import mean
from time import perf_counter

from weekend_audit import LIB, OUT, inputs, player, snapshots

import rival_history
from live_timing import driver_codes, forecast, surface_for

DEST = Path("output/rival-audit")


def review(arg):
    row, refresh, fixed = arg
    path = LIB / row["id"] / "manifest.json"
    pit, samples = snapshots(path, None, refresh)
    if not samples:
        return [], [], []
    _, kind = inputs(samples[0][1], json.loads(path.read_bytes())["startedMs"])
    patterns = rival_history.load(
        LIB, samples[0][1], json.loads(path.read_bytes())["startedMs"]
    )
    forecasts = {}
    times = []
    for t, raw in samples:
        me = player(raw)
        if not me or raw["weather"] not in range(6) or not me["lap"]:
            continue
        if kind:
            raw = {**raw, "raceKind": kind}
        raw = {**raw, "rivalPatterns": patterns}
        codes = driver_codes(raw["cars"])
        cars = [
            dict(c, code=codes[c["slot"]])
            for c in sorted(raw["cars"], key=lambda c: c["position"])
        ]
        start = perf_counter()
        f, _ = forecast(
            raw,
            cars,
            next(c for c in cars if c["slot"] == me["slot"]),
            surface_for(raw["weather"]),
            (),
            raw.get("pitLossMs", pit),
            directions=True,
        )
        times.append(round(1000 * (perf_counter() - start), 3))
        for c in cars:
            r = (f or {}).get("rivals", {}).get(c["code"])
            if not r or c["pit"] or not c.get("stints") or c["lap"] < 1:
                continue
            n = sum(end < 255 for end, _ in c["stints"])
            plan = r["projectedStops"]
            at = r.get("nextPitLap", plan[0][0] if plan else None)
            forecasts[t, c["slot"]] = {
                "t": t,
                "slot": c["slot"],
                "lap": c["lap"],
                "epoch": raw["epoch"],
                "n": n,
                "stint": c["stints"][:n],
                "tyre": c["compound"],
                "sc": raw["safety"],
                "at": at,
                "window": r["window"],
                "count": r.get("expectedStops", n + len(plan)),
                "prob": list(r["probability"]),
                "probs": r.get("stopProbabilities"),
            }
    # Backwards join only for scoring. Never give the prediction access to a later frame.
    # Keep laps completed before a flashback, discard superseded laps on its old branch.
    limits = {}
    for _, r in reversed(samples):
        e = r["epoch"]
        for c in r["cars"]:
            limits[e, c["slot"]] = min(limits.get((e, c["slot"]), 999), c["lap"])
    final = samples[-1][1]
    results = {c["slot"]: c for c in final["cars"]}
    per_lap = {}
    for x in forecasts.values():
        c = results.get(x["slot"])
        if (
            not c
            or any(
                e > x["epoch"] and slot == x["slot"] and at <= x["lap"]
                for (e, slot), at in limits.items()
            )
            or not c.get("stints")
            or c["stints"][: x["n"]] != x["stint"]
        ):
            continue
        stops = [end + 1 for end, _ in c["stints"] if end < 255]
        actual = stops[x["n"]] if len(stops) > x["n"] else None
        if actual is not None and (actual < x["lap"] or actual > c["lap"]):
            continue
        finished = (
            (c["result"] == 3 or (c["lap"] == final["totalLaps"] and c["result"] == 2))
            and c["pitStops"] == len(stops)
            and not c["pit"]
        )
        if c["stints"][-1][1] != x["tyre"] and len(stops) == x["n"]:
            continue
        if not finished and actual is None:
            continue
        key = x["slot"], x["lap"]
        per_lap.setdefault(
            key,
            dict(
                x,
                id=row["id"],
                track=row["track"],
                actual=actual,
                total=len(stops) if finished else None,
            ),
        )
    locked = []
    if fixed is not None:
        for w in fixed:
            r = forecasts.get((w["t"], w["slot"]))
            locked.append(
                dict(w, window=r["window"] if r else None, at=r["at"] if r else None)
            )
    else:
        for change in (row.get("outcome") or {}).get("changes", []):
            candidates = [
                d["t"]
                for d in row["decisions"]
                if d["lap"] == change["lap"] and d["reason"] == change["reason"]
            ]
            for w in change["rivalWindows"]:
                t = next(
                    (
                        t
                        for t in reversed(candidates)
                        if (t, w["slot"]) in forecasts
                        and list(forecasts[t, w["slot"]]["window"] or []) == w["window"]
                    ),
                    None,
                )
                if t is not None:
                    locked.append(
                        dict(w, id=row["id"], t=t, at=forecasts[t, w["slot"]]["at"])
                    )
    return list(per_lap.values()), locked, times


def write_pairs(path, old, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(
            [
                "recording",
                "track",
                "time_ms",
                "slot",
                "lap",
                "tyre",
                "safety",
                "stops_done",
                "actual_next",
                "old_next",
                "new_next",
                "actual_total",
                "old_total",
                "new_total",
                "old_now_pct",
                "new_now_pct",
                "old_within3_pct",
                "new_within3_pct",
                "new_count_pct",
            ]
        )
        for a, b in zip(old, rows, strict=True):
            writer.writerow(
                [
                    b["id"],
                    b["track"],
                    b["t"],
                    b["slot"],
                    b["lap"],
                    b["tyre"],
                    b["sc"],
                    b["n"],
                    b["actual"],
                    a["at"],
                    b["at"],
                    b["total"],
                    a["count"],
                    b["count"],
                    a["prob"][0],
                    b["prob"][0],
                    a["prob"][1],
                    b["prob"][1],
                    b["probs"],
                ]
            )


def metrics(rows, locked, times):
    def hit(x):
        return bool(x["window"] and x["window"][0] <= x["actual"] <= x["window"][1])

    def rate(xs):
        values = list(xs)
        return round(mean(values) * 100, 2) if values else None

    stops = [r for r in rows if r["actual"] is not None]
    finish = [r for r in rows if r["total"] is not None]
    no = [r for r in finish if r["actual"] is None]
    return {
        "rows": len(rows),
        "files": len({r["id"] for r in rows}),
        "tracks": len({r["track"] for r in rows}),
        "stops": len(stops),
        "window": rate(hit(r) for r in stops),
        "width": round(
            mean(r["window"][1] - r["window"][0] + 1 for r in stops if r["window"]), 2
        ),
        "timing": [
            rate(r["at"] is not None and abs(r["actual"] - r["at"]) <= k for r in stops)
            for k in (0, 1, 2)
        ],
        "noMore": [len(no), rate(r["at"] is None for r in no)],
        "count": [len(finish), rate(r["total"] == r["count"] for r in finish)],
        "byCount": {
            k: [len(s), rate(r["count"] == k for r in s)]
            for k in (0, 1, 2, 3)
            if (s := [r for r in finish if r["total"] == k])
        },
        "brier": [
            round(
                mean(
                    (
                        x["prob"][i] / 100
                        - int(x["actual"] is not None and x["actual"] < x["lap"] + n)
                    )
                    ** 2
                    for x in rows
                ),
                5,
            )
            for i, n in enumerate((1, 3, 5))
        ],
        "locked": [
            len(locked),
            sum(hit(w) for w in locked),
            rate(hit(w) for w in locked),
        ],
        "wallP95ms": sorted(times)[int(0.95 * len(times))],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument(
        "--index",
        action="store_true",
        help="Seed relative stint lengths from completed recorded sessions",
    )
    args = parser.parse_args()
    DEST.mkdir(parents=True, exist_ok=True)
    if args.stage == "before" and (DEST / "before.json").exists():
        parser.error("Baseline already captured. Use a new stage name.")
    races = json.loads((OUT / "12.json").read_bytes())["rows"]
    if args.index:
        for row in races:
            path = LIB / row["id"] / "manifest.json"
            manifest = json.loads(path.read_bytes())
            _, samples = snapshots(path, manifest, False)
            if samples:
                rival_history.record(
                    LIB, samples[-1][1], manifest["startedMs"] + manifest["durationMs"]
                )
    old = (
        json.loads((DEST / "before.json").read_bytes())
        if args.stage != "before"
        else None
    )
    with ProcessPoolExecutor(max_workers=6) as pool:
        batches = list(
            pool.map(
                review,
                [
                    (
                        r,
                        args.refresh,
                        [x for x in old["locked"] if x["id"] == r["id"]]
                        if old
                        else None,
                    )
                    for r in races
                ],
            )
        )
    rows, locked, times = ([x for b in batches for x in b[i]] for i in range(3))

    def key(x):
        return x["id"], x["t"], x["slot"], x["actual"], x["total"]

    if old:
        assert list(map(key, rows)) == list(map(key, old["rows"]))
        write_pairs(DEST / (args.stage + ".csv"), old["rows"], rows)
    summary = metrics(rows, locked, times)
    print(summary)
    (DEST / (args.stage + ".json")).write_text(
        json.dumps({"summary": summary, "rows": rows, "locked": locked}),
        encoding="utf8",
    )
