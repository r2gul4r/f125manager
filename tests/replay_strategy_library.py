"""Run the deployed reducer on every archive. Sample decisions on the supplied interval and at EOF."""

import argparse
import csv
import io
import json
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
from demo_strategy import Plan
from live_timing import live_frame
from race_strategy import gp_key
from strategy_calls import accepted, apply_strategy, proposal
from strategy_journal import active as active_decisions
from voice_control import Microphone


def audit(path, step_ms):
    reader = f125_core.Replay(path.parent)
    manifest = json.loads(path.read_bytes())
    library = path.parent.parent
    uid = str(manifest["uid"])
    decisions = []
    db = library / "gp-strategy.sqlite3"
    if db.exists():
        with closing(
            sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        ) as con:
            decisions = con.execute(
                f"SELECT rowid,gp,lap,clock,label,plan FROM plan_decisions WHERE uid=? AND {active_decisions(con)} ORDER BY lap,clock,rowid",
                (uid,),
            ).fetchall()
    rows = []
    waits = Counter()
    priced_rows = 0
    forecast_frames = 0
    # Exercise production duplicate suppression with an always-ready silent sink.
    mic = Microphone(0, library)
    mic.process = SimpleNamespace(stdin=io.StringIO())
    previous = plan = prior_key = None
    for ms in [*range(0, reader.duration_ms, step_ms), reader.duration_ms]:
        raw = reader.advance(ms)
        if raw.get("sessionType") not in (15, 16, 17, 19, 20):
            continue
        player = next((c for c in raw["cars"] if c["slot"] == raw["player"]), None)
        timing = raw["epoch"], raw.get("timingFrame")
        if not player or raw["spectating"] or raw.get("paused") or previous == timing:
            continue
        if previous and previous[0] != timing[0]:
            prior_key = plan = None
        previous = timing
        lap = player["lap"]
        matches = [
            d
            for d in decisions
            if d[1] == gp_key(raw, False) and (d[2], d[3]) <= (lap, player["currentMs"])
        ]
        if matches:
            key, _, accepted_lap, _, label, payload = matches[-1]
            if prior_key != key:
                saved = json.loads(payload)
                candidate = Plan(
                    saved["start"],
                    tuple((s["lap"], s["tyre"]) for s in saved["stops"]),
                    saved.get("strategyEvidence") or {"acceptedLap": accepted_lap},
                )
                plan = (
                    candidate
                    if saved.get("strategyEvidence")
                    else accepted(candidate, live_frame(raw))
                )
                prior_key = key
        else:
            prior_key = plan = None
        frame = live_frame(raw, accepted_plan=plan, defer_policy=True)
        if not frame:
            waits["no frame"] += 1
            continue
        if matches:
            frame["selectedPlan"] = label
        forecast = frame.get("forecast") or {}
        if forecast:
            forecast_frames += 1
            for candidate in [*forecast["plans"], *forecast.get("attackOptions", ())]:
                ms_left = candidate["remainingMs"]
                assert ms_left > 0 and sum(candidate["timeCostsMs"].values()) == ms_left
                assert candidate.get("attackMs", ms_left) == candidate["timeLeftMs"] == ms_left
                laps = [s["lap"] for s in candidate["stops"]]
                assert all(lap <= n < frame["totalLaps"] for n in laps) and laps == sorted(set(laps))
                assert all(1 <= rank <= len(raw["cars"]) for rank in candidate["scenarioRanks"])
                priced_rows += 1
            for rejoin in forecast.get("tyreExits", ()):
                assert (rejoin["aheadGapMs"] or 0) >= 0 and (rejoin["behindGapMs"] or 0) >= 0
        call = proposal(frame) or {}
        rec = forecast.get("recommended")
        best = next((p for p in forecast.get("plans", ()) if p["id"] == rec), {})
        if not rec:
            waits[frame.get("forecastWait") or "outside forecast conditions"] += 1
        apply_strategy(frame, plan)
        shown = frame.get("strategyCall") or {}
        comparison = frame.get("attackComparison") or {}
        if plan and shown:
            assert comparison["change"] and comparison["gainMs"] > comparison["thresholdMs"]
            assert comparison["clearedScenarios"] > 0
        mic.status = "ready"
        announce = bool(
            plan
            and shown.get("strong")
            and mic.announce_late(
                frame["session"], frame["cars"][frame["player"]]["tyre"], lap, shown
            )
        )
        rows.append(
            {
                "recording": path.parent.name,
                "uid": uid,
                "track": raw.get("track"),
                "ms": ms,
                "epoch": timing[0],
                "lap": lap,
                "position": player["position"],
                "flag": frame["flag"],
                "surface": frame["weather"]["surface"],
                "recommended": rec,
                "passing_ms": forecast.get("passingCostMs"),
                "matched_drivers": forecast.get("trafficEvidence", {}).get("matchedDrivers", 0),
                "pass_delay_ms": forecast.get("trafficEvidence", {}).get("observedDelayMs"),
                "duels": json.dumps(raw.get("cleanBattles", [])),
                "atypical": json.dumps(forecast.get("excludedPaceLaps", [])),
                "projected_rank": best.get("scenarioRanks", [None]*5)[2],
                "lane_samples": sum(s.get("laneElapsedMs") is not None for s in raw.get("pitWork",{}).values()),
                "sensor_laps": len(raw.get("driverLapSensors", [])),
                "schedule": json.dumps(best.get("stops")),
                "kind": call.get("kind"),
                "target": call.get("target"),
                "strong": call.get("strong"),
                "cases": json.dumps(call.get("comparisons", [])),
                "speech": call.get("speech"),
                "advice": " ".join(frame.get("raceAdvice", {})),
                "accepted_decision": prior_key,
                "holding": frame.get("holdingPlan"),
                "accepted_call": shown.get("kind") if plan else None,
                "change_reason": shown.get("evidence"),
                "accepted_speech": shown.get("speech") if plan else None,
                "new_radio_call": announce,
                "hold_ranks": json.dumps(comparison.get("holdRanks")),
                "attack_ranks": json.dumps(comparison.get("attackRanks")),
                "attack_stops": json.dumps(comparison.get("attackStops")),
                "hold_stops": json.dumps(comparison.get("acceptedStops")),
                "gain_ms": comparison.get("gainMs"),
                "threshold_ms": comparison.get("thresholdMs"),
                "upside": comparison.get("upside"),
                "downside": comparison.get("downside"),
                "cleared_scenarios": comparison.get("clearedScenarios"),
                "options": comparison.get("evaluatedOptions"),
                "fastest_gain_ms": comparison.get("fastestGainMs"),
                "above_error_options": comparison.get("aboveErrorOptions"),
                "error_profile": json.dumps(frame.get("strategyError")),
            }
        )
    return {
        "recording": path.parent.name,
        "uid": uid,
        "track": manifest["track"],
        "session_type": manifest["sessionType"],
        "classification": (raw.get("finalClassification") or {}).get("position"),
        "rejected": raw["rejected"],
        "samples": len(rows),
        "forecasts": sum(bool(row["recommended"]) for row in rows),
        "forecast_frames": forecast_frames,
        "priced_rows": priced_rows,
        "waits": json.dumps(waits),
    }, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--step-ms", type=int, default=1000)
    args = parser.parse_args()
    if args.step_ms < 1:
        parser.error("--step-ms must be positive")
    args.output.mkdir(parents=True, exist_ok=True)
    paths = sorted(args.library.glob("*/manifest.json"))
    if not paths:
        raise SystemExit("No recording manifests")
    with (
        ProcessPoolExecutor(max_workers=3) as pool,
        (args.output / "recordings.csv").open(
            "w", newline="", encoding="utf-8-sig"
        ) as runs,
        (args.output / "samples.csv").open(
            "w", newline="", encoding="utf-8-sig"
        ) as samples,
    ):
        rw = sw = None
        for i, (summary, rows) in enumerate(
            pool.map(partial(audit, step_ms=args.step_ms), paths), 1
        ):
            if rw is None:
                rw = csv.DictWriter(runs, fieldnames=list(summary))
                rw.writeheader()
            rw.writerow(summary)
            if rows:
                if sw is None:
                    sw = csv.DictWriter(samples, fieldnames=list(rows[0]))
                    sw.writeheader()
                sw.writerows(rows)
            if i % 20 == 0 or i == len(paths):
                print(f"{i}/{len(paths)}", flush=True)


if __name__ == "__main__":
    main()
