"""Read-only comparison of recorded calls and the driver's actual stint history."""

import itertools
import json
import sqlite3
from contextlib import closing
from functools import lru_cache

import f125_core
import strategy_journal
import strategy_trace
import strategy_validation
from live_timing import COMPOUNDS, pit_comparisons
from practice_sim import player
from race_strategy import gp_key


def window_results(raw, windows):
    # Compare only a confirmed subsequent change. A truncated recording is not a miss.
    by_slot = {car["slot"]: car for car in raw["cars"]}
    results = []
    for prediction in windows:
        if not isinstance(prediction, dict):
            continue
        car = by_slot.get(prediction["slot"], {})
        stints = car.get("stints", ())
        n = prediction["completed"]
        if n + 1 >= len(stints) or stints[n][0] >= 255:
            continue
        at = stints[n][0] + 1
        low, high = prediction["window"]
        results.append({**prediction, "actual": at, "hit": low <= at <= high})
    return results


def review(raw, decisions, events=None):
    car = player(raw)
    if not car or raw.get("spectating"):
        return None
    stints = car.get("stints", ())
    actual = [
        {"lap": end + 1, "tyre": COMPOUNDS.get(new)}
        for (end, _), (_, new) in itertools.pairwise(stints)
        if end < 255
    ]
    official = raw.get("finalClassification")
    if official and official.get("slot") == car["slot"]:
        result = official["position"] if official["status"] == 3 else None
    else:
        official = None
        result = car["position"] if car.get("result") == 3 else None
    final_kg = car.get("finishFuelKg") if result else None
    full_distance = result and official and official.get("laps") == raw.get("totalLaps")
    events = events or {}
    changes = []
    prices = []
    restarts = []
    for lap, clock, label, payload, *ids in decisions:
        revision = ids[0] if ids else None
        saved = json.loads(payload)
        basis = saved.get("strategyEvidence") or {}
        if (lap, clock) > (car["lap"], car["currentMs"]) and not result:
            continue
        if (
            basis.get("automatic")
            and not basis.get("changeReason")
            and basis.get("action") != "serviced"
        ):
            continue
        metric = basis.get("metrics") or {}
        target = metric.get("central")
        hold = metric.get("hold")
        matched = bool(
            result
            and stints
            and stints[-1][0] == 255
            and car.get("pitStops", len(stints) - 1) == len(stints) - 1
            and COMPOUNDS.get(stints[0][1]) == saved["start"]
            and saved["stops"] == actual
        )
        fuel = basis.get("estimatedFuelAtFinish")
        count = basis.get("priorServices")
        event_list = []
        for event in events.get(revision, []):
            if event["kind"] == "forecast":
                prices.append({**event["detail"], "revision": revision})
            else:
                event_list.append(event)
        prior = basis.get("priorStops")
        for change in basis.get("restartServices", ()):
            restart = {
                "lap": change["lap"],
                "tyre": COMPOUNDS[change["after"]],
                "from": COMPOUNDS[change["before"]],
            }
            if restart not in restarts:
                restarts.append(restart)
        current_mass = basis.get("currentFuelKg")
        expected = saved["stops"][count:] if count is not None else None
        # A later change can supersede the target. Expose the next real
        # stop separately from verification of the complete schedule.
        # The game's replacement history may omit a red-flag set. Do not
        # label that restart as a visit to the pit lane.
        missing = min(len(restarts), max(0, (car.get("pitStops") or 0) - len(actual)))
        observed_index = count - missing if count is not None else None
        actual_next = (
            actual[observed_index]
            if observed_index is not None and 0 <= observed_index < len(actual)
            else None
        )
        if actual_next and actual_next["lap"] < lap:
            actual_next = None
        changes.append(
            {
                "lap": lap,
                "label": label,
                "start": saved["start"],
                "stops": saved["stops"],
                "revision": revision,
                "clock": clock,
                "action": basis.get("action"),
                "replaces": basis.get("replaces"),
                "reason": basis.get("changeReason") or basis.get("action") or "manual",
                "previous": prior,
                "next": expected[0] if expected else None,
                "actualNext": actual_next,
                "restarts": list(restarts),
                "comparison": basis.get("comparison"),
                "condition": basis.get("condition"),
                "weather": basis.get("weatherReview"),
                "shadow": basis.get("shadow"),
                "events": event_list,
                "estimated": target,
                "hold": hold[2] if hold else None,
                "matched": matched,
                "places": metric.get("places"),
                "gainMs": metric.get("gainMs"),
                "finishError": result - target if matched and target else None,
                "estimatedFuelKg": fuel,
                "forecastBurnKg": (basis.get("fuelProjection") or {}).get("burnKg"),
                "observedBurnKg": round(current_mass - final_kg, 3)
                if final_kg is not None and current_mass is not None
                else None,
                "fuelErrorKg": round(final_kg - fuel, 3)
                if full_distance and fuel is not None and final_kg is not None
                else None,
                "rivalWindows": window_results(raw, basis.get("rivalWindows", ())),
                "fittedLife": basis.get("fittedLife"),
                "lapsToService": actual_next["lap"] - lap + 1 if actual_next else None,
            }
        )
    # Do not turn a legacy manifest split during a pause into an extra stop.
    physical = {p[3] for p in raw.get("replayedVisits", ())}
    visits = [
        {
            **strategy_validation.classify_visit(s),
            "lap": s["lap"],
            "observed": s["actual"],
            "estimated": s["predicted"],
            "recalculated": s.get("recalculated"),
            "measuredMs": s.get("measuredLossMs"),
            "predictedMs": (s.get("entryScenarios") or [[None, None]])[0][1],
        }
        for s in pit_comparisons(raw)
        if "replayedVisits" not in raw or s["entryMs"] in physical
    ]
    return {
        "changes": changes,
        "validation": strategy_validation.review_prices(prices, raw, visits),
        "actual": actual,
        "restarts": restarts,
        "finish": result,
        "finishFuelKg": final_kg,
        "finishSource": "classification" if official else "timing",
        "finalPenaltySeconds": official["penaltySeconds"] if official else None,
        "pits": visits,
        "lap": car["lap"],
    }


@lru_cache(maxsize=8)
def final_snapshot(directory, revision):
    reader = f125_core.Replay(directory)
    return reader.advance(reader.duration_ms)


def recording_review(directory):
    raw = final_snapshot(directory, (directory / "manifest.json").stat().st_mtime_ns)
    if raw.get("sessionType") not in (15, 16, 17, 19, 20) or not raw.get("cars"):
        return None
    return stored_review(
        directory.parent / "gp-strategy.sqlite3", {**raw, "recordingId": directory.name}
    )


def stored_review(db_path, raw):
    decisions = []
    events = {}
    if db_path.exists():
        with closing(
            sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            decisions = db.execute(
                f"SELECT lap,clock,label,plan,rowid FROM plan_decisions WHERE gp=? AND uid=? AND {strategy_journal.active(db)} ORDER BY rowid",
                (gp_key(raw, False), str(raw["uid"])),
            ).fetchall()
            events = strategy_trace.read(db, gp_key(raw, False), str(raw["uid"]))
    return review(raw, decisions, events)
