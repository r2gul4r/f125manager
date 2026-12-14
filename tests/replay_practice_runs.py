"""Audit registered DDU practice runs and simulate their weekend's recorded grids."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
from live_timing import ddu_strategy_phase
from practice_sim import (
    RaceSim,
    can_arm,
    completed_lap,
    fp_input,
    meeting,
    player,
    strategy_profiles,
)
from race_life import project, race_context
from race_strategy import RacePlanStore


def replay_run(path, store, weekend, saved, step=100):
    sim = RaceSim(store)
    reader = f125_core.Replay(path)
    first_timed = None
    for at in range(0, reader.duration_ms + 1, step):
        raw = fp_input(reader.advance(at))
        tick = raw.get("timingFrame") or 0
        if sim.phase == "idle":
            if not (saved["start"] <= tick < saved["laps"][0]["end"]["frame"]
                    and can_arm(raw) and meeting(raw) == weekend):
                continue
            sim.arm(raw, f"{raw['uid']}/{raw['epoch']}")
        sim.observe(raw)
        me = player(raw)
        if first_timed is None and me and me.get("driverStatus") == 1 and not me.get("pit") and me.get("currentMs"):
            first_timed = me["lap"]
        # A slower observer can land several frames after the garage return.
        # Still verify the exact run, lap history and return state below.
        if sim.last and abs(sim.last["endFrame"] - saved["endFrame"]) <= max(15, int(step * 0.15)):
            break
    else:
        raise AssertionError(f"Programme did not return to its recorded garage at {path.name}")
    # Independent finish evidence: player's numbered SessionHistory at pit return.
    expected = list(range(first_timed, me["lap"]))
    counted = [r for r in sim.last["laps"] if completed_lap(r)]
    assert [r["lap"] for r in counted] == expected, (path.name, expected, counted)
    # Even legacy rows with a stale used flag must not alter the race inputs.
    assert strategy_profiles([sim.last]) == strategy_profiles([{**sim.last, "laps": counted}])
    assert all(r["lap"] < me["lap"] for r in sim.last["laps"] if r["used"])
    history = me.get("history", ())
    checked = 0
    for row in counted:
        if row["lap"] <= len(history) and history[row["lap"] - 1][0]:
            assert row["ms"] == history[row["lap"] - 1][0]
            checked += 1
    print(path.name, "laps", expected, "timings", [r["ms"] for r in counted],
          "matched history", checked, "pit return", me["lap"], "used", sim.last["lapsUsed"])
    return sim.last


def grid_sample(path, weekend, step=500):
    reader = f125_core.Replay(path)
    for at in range(0, min(reader.duration_ms, 180000) + 1, step):
        raw = race_context(reader.advance(at))
        if meeting(raw) == weekend and ddu_strategy_phase(raw) == "grid" and (player(raw) or {}).get("tyreSets"):
            return raw, raw.get("pitLossMs") or reader.pit_loss_ms
    return None


def audit(root, scratch, step=100):
    store = RacePlanStore(scratch).programmes
    db = sqlite3.connect((root / "gp-strategy.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    completed = {}
    try:
        runs = db.execute("""SELECT weekend, uid, end_ms, data FROM programme_runs
            WHERE json_extract(data,'$.source')='ddu' AND json_extract(data,'$.invalidatedMs') IS NULL
            ORDER BY end_ms""")
        for weekend, uid, end_ms, data in runs:
            paths = []
            for manifest in root.glob(f"*-{int(uid):016x}/manifest.json"):
                info = json.loads(manifest.read_text(encoding="utf-8"))
                if info["startedMs"] <= end_ms <= info["startedMs"] + info["durationMs"] + 2000:
                    paths.append(manifest.parent)
            if len(paths) != 1:
                raise ValueError(f"Expected one FP recording for {uid}, found {len(paths)}")
            result = replay_run(paths[0], store, weekend, json.loads(data), step)
            completed.setdefault(weekend, []).append((end_ms, result))
        races = db.execute("""SELECT gp,uid,json_extract(summary,'$.sessionName') FROM sessions
            WHERE json_extract(summary,'$.sessionName') IN ('Race','Race 2','Race 3','Sprint')""")
        for gp, uid, name in races:
            if not uid.isdecimal():
                continue
            for path in sorted(root.glob(f"*-{int(uid):016x}")):
                for key, runs in completed.items():
                    season, _, save, event, track = key.split("/")
                    if gp != f"live/{season}/{track}/{save}/{event}":
                        continue
                    profiles = strategy_profiles([r for end, r in runs if end <= int(path.name.split("-")[0]) // 1000])
                    grid = grid_sample(path, key, step)
                    if not grid or not profiles:
                        continue
                    raw, pit_ms = grid
                    raw["raceKind"] = "sprint" if name == "Sprint" else "race"
                    chart = project(raw, None, profiles, pit_ms)
                    if chart:
                        print("GRID", path.name, key, name, chart["total"], "weather", raw["weather"],
                              "pit ms", pit_ms, "fuel", chart["fuel"], "source", chart["fuelSource"],
                              "stints", [(s["tyre"], s["end"]) for s in chart["segments"]], "profiles", profiles)
                        for tyre in ("S", "M", "H"):
                            option = project({**raw, "gridStart": tyre}, None, profiles, pit_ms)
                            if option and option["segments"]:
                                print("  start", tyre, [(s["tyre"], s["end"]) for s in option["segments"]],
                                      "estimated ms", option["durationMs"])
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--step-ms", type=int, choices=(100, 400), default=400)
    with TemporaryDirectory() as scratch:
        audit(Path("data/recordings"), scratch, parser.parse_args().step_ms)
