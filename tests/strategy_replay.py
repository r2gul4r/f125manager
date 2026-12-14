"""Deterministic 400 ms strategy regression, isolated from the live DB, MFD and audio.

Run from the repo root. Use separate output directories for each version.
All input packet streams are replayed, including inactive and practice sessions.
A file is a new receiver lifetime. Never import a later decision from its SQLite history.
"""

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import strategy_evaluation as evaluation
import weekend_audit as audit

import f125_core
import race_strategy
import strategy_restart
import strategy_review
import strategy_trace
import strategy_validation as validation
from game_mfd import RacePitSync
from live_timing import driver_codes, legal_finish, surface_for
from practice_programmes import mode_id
from practice_sim import player
from voice.strategy_radio import race_call

TICK_MS = 400
RACES = (15, 16, 17, 19, 20)


def ticks(duration):
    yield from range(0, duration, TICK_MS)
    yield duration


def seed(view, raw, before, loss):
    runs, view.grid_kind = audit.inputs(raw, before)
    view.weekend = (audit.meeting(raw), raw["uid"], None)
    view.rival_patterns = audit.rival_history.load(audit.LIB, raw, before)
    view.results = runs
    view.profiles = audit.strategy_profiles(runs)
    if runs and not audit.meeting(raw).startswith("session/"):
        data = audit.WeekendPlans.recorded(
            audit.LIB / "gp-strategy.sqlite3",
            audit.meeting(raw),
            str(runs[0]["session"]),
            str(raw["uid"]),
        )
        view.service.chain.remember(
            audit.meeting(raw), "race", audit.preview_chart(data, runs, loss, None)
        )


class ReplayPitSync(RacePitSync):
    """Run the live pit queue with a dry-run destination. No game I/O."""

    def __init__(self):
        super().__init__(None, send=None)
        self.requests = []
        self.elapsed = None

    def submit(self, raw, frame, plan):
        before = len(self.requests)
        super().submit(raw, frame, plan)
        if before != len(self.requests):
            self.requests[-1].update(
                t=self.elapsed,
                lap=frame["lap"],
                observedVisits=player(raw)["pitStops"],
                epoch=raw["epoch"],
                tick=raw.get("timingFrame"),
            )

    def start(self):
        self.attempts += 1
        self.phase = "simulated"
        self.requests.append(
            {
                "revision": self.plan_revision,
                "at": self.stops[0][0],
                "tyre": self.stops[0][1],
            }
        )


class Announcements:
    """The same text and debounce as live radio. Does not model playback time."""

    def __init__(self):
        self.pending = self.heard = None
        self.since = 0
        self.messages = []
        self.links = []

    def observe(self, t, frame):
        call = race_call(frame)
        message = None
        if call:
            self.heard, message = call.delivery(self.heard)
        if message != self.pending:
            self.pending = message
            self.since = t
        elif message and t - self.since >= 650 and self.heard != call:
            self.messages.append([t, list(message)])
            self.links.append([t, call.session, call.lap, call.revision])
            self.heard = call


def valid_cost(opt, lap, end):
    stops = [x["lap"] for x in opt["stops"]]
    return (
        stops == sorted(set(stops))
        and all(lap <= n < end for n in stops)
        and sum(opt["timeCostsMs"].values()) == opt["remainingMs"]
        and opt["remainingMs"] > 0
    )


def record_lap(frame, raw, me, t):
    fc = frame["forecast"]
    return {
        "epoch": raw["epoch"],
        "tick": raw.get("timingFrame"),
        "lap": me["lap"],
        "t": t,
        "mode": mode_id(raw),
        "left": raw["totalLaps"] - me["lap"] + 1,
        "margin": frame.get("strategyError"),
        "candidates": frame.get("candidateSearch"),
        "comparison": frame.get("decisionComparison"),
        "heldBecause": frame.get("holdReason"),
        "condition": frame.get("conditionalPit"),
        "shadow": frame.get("shadow"),
        "fp": bool(frame.get("practiceEvidence")),
        "fuel": frame.get("fuelProjection"),
        "fpRate": (frame.get("practiceEvidence") or {}).get("kgPerLap"),
        "tank": me.get("fuelKg") if me.get("fuelStatusFresh", True) else None,
        "fuelMarginLaps": me.get("fuelMarginLaps"),
        "available": fc.get("acceptedAvailable"),
        "fitted_ok": fc.get("canStretchFittedSet"),
        "surface": raw["weather"],
        "strategy": frame.get("acceptedStops"),
        "rank": frame.get("acceptedFinishPosition"),
        "expectedRank": (fc.get("acceptedExpectation") or {}).get("rank"),
        "flag": frame["flag"],
        "pos": me["position"],
        "visits": me.get("pitStops"),
        "fitted": me.get("compound"),
        "life": frame.get("fittedLife"),
        "auto": frame.get("automaticStrategy"),
        "held": frame.get("holdingPlan"),
        "locked": frame.get("pitLocked"),
    }


def record_rivals(forecasts, raw, frame, t):
    rivals = frame["forecast"].get("rivals") or {}
    if not rivals:
        return
    codes = driver_codes(raw["cars"])
    mine = player(raw)
    for c in raw["cars"]:
        key = (raw["epoch"], c["slot"], c["lap"])
        if key in forecasts or c["pit"] or not c["lap"] or not c.get("stints"):
            continue
        pred = rivals.get(codes[c["slot"]])
        if not pred or not pred.get("stopProbabilities"):
            continue
        prev = [s for s in c["stints"] if s[0] < 255]
        fitted = next(
            (s for s in c.get("tyreSets", ()) if s[5] and s[0] == c.get("compound")),
            None,
        )
        forecasts[key] = {
            "near": abs(c["position"] - mine["position"]) <= 2,
            "safety": raw.get("safety"),
            "weather": raw.get("weather"),
            "totalLaps": raw["totalLaps"],
            "stockLife": fitted[3] if fitted else None,
            "age": c.get("age"),
            "noMore": pred.get("noMoreStops"),
            "range": pred.get("window"),
            "countProb": pred["stopProbabilities"],
            "trend": pred.get("trend"),
            "lapProb": pred.get("pitByLap"),
            "t": t,
            "prior": prev,
            "at": pred.get("nextPitLap"),
            "count": pred.get("expectedStops"),
            "tyre": c.get("compound"),
            "prob": pred["probability"],
            "mismatch": surface_for(raw["weather"])
            != {7: 1, 8: 2}.get(c["compound"], 0),
        }


def rival_digests(predictions):
    """Hash all forecasts, even ones with missing outcomes or later rewinds."""
    grouped = {}
    for key, row in predictions.items():
        grouped.setdefault(row["t"], []).append((key, row))
    for t, batch in grouped.items():
        encoded = json.dumps(batch, sort_keys=True, allow_nan=False).encode()
        yield [t, len(batch), hashlib.sha256(encoded).hexdigest()]


def score_rivals(predictions, limits, final):
    # Only this function sees future stints. Superseded branches cannot score.
    results = {c["slot"]: c for c in final.get("cars", ())}
    scored = {}
    for (epoch, slot, lap), row in predictions.items():
        c = results.get(slot)
        if (
            not c
            or not c.get("stints")
            or any(e > epoch and s == slot and l <= lap for (e, s), l in limits.items())
        ):
            continue
        label = validation.rival_outcome({**row, "lap": lap}, c)
        if label is None:
            continue
        scored.setdefault(
            (slot, lap),
            dict(
                row,
                epoch=epoch,
                slot=slot,
                lap=lap,
                **label,
            ),
        )
    return list(scored.values())


def matched_laps(laps, raw):
    # Compatibility slice for old reports. Full coverage is in lapStats.
    result = validation.outcome(raw)
    matched = []
    for row in laps:
        if (
            row["epoch"] == raw["epoch"]
            and validation.path_status(row, result) == "observed"
        ):
            matched.append(
                {
                    "t": row["t"],
                    "lap": row["lap"],
                    "stops": row["strategy"],
                    "rank": row["rank"],
                    "actual": result["rank"],
                }
            )
    return matched


def rank_book(frame, plan, raw, t):
    """Freeze simultaneous prices before trimming the private sample arrays.

    No old decisions or race results are inputs. Only the offline scoring
    pass can join a baseline plan to a price on the very same packet.
    """
    fc = frame.get("forecast") or {}
    if "_rankCases" not in fc:
        return None
    prices = {}
    candidates = [
        *fc.get("plans", ()), *fc.get("searchOptions", ()), fc.get("basePlan"),
        *fc.get("weatherOptions", ()), *fc.get("neutralOptions", ()),
    ]

    def add(stops, ev):
        if ev is not None:
            name = evaluation.schedule(stops)
            value = [ev["rank"], ev["timeMs"]]
            if prices.setdefault(name, value) != value:
                raise ValueError("Conflicting clocks on the same physical schedule")

    for row in candidates:
        if race_strategy.usable_direction(row):
            add(row["stops"], row.get("expectation"))
    if plan and fc.get("acceptedAvailable"):
        held = race_strategy.remaining_stops(frame, plan)
        if all(s["lap"]>=frame["lap"] for s in held):
            add(held, fc.get("acceptedExpectation"))
    return {
        "t":t, "epoch":raw["epoch"], "tick":raw["timingFrame"], "lap":frame["lap"],
        "prices":prices, "model":fc["rankModel"],
    }


def replay(path, *, as_recorded=False):
    m = json.loads(path.read_bytes())
    stream = (f125_core.Replay if as_recorded else f125_core.Replay.for_validation)(
        path.parent
    )
    race = m.get("sessionType") in RACES
    row = {
        "id": path.parent.name,
        "uid": str(m["uid"]),
        "track": m.get("track"),
        "kind": m.get("sessionType"),
        "manifest": hashlib.sha256(path.read_bytes()).hexdigest(),
        "protocol": "archive-control-v1" if as_recorded else "blind-400ms-v1",
        "model": validation.model_id(),
        "startedMs": m["startedMs"],
        "durationMs": stream.duration_ms,
        "excludedSeeds": len(m.get("observationSeeds", ())) - stream.prior_count,
        "ticks": 0,
        "steps": 0,
        "errors": [],
        "commits": [],
        "alerts": [],
        "delayReviews": [],
        "reactionReviews": [],
        "rankBooks": [],
        "priced": 0,
    }
    apply = race_strategy.apply_strategy

    def inspect(frame, plan=None):
        # Only the first render at a clock can quote the pre-commit paths.
        if (not row["rankBooks"] or row["rankBooks"][-1]["t"] != t) and (
            book := rank_book(frame, plan, raw, t)
        ):
            row["rankBooks"].append(book)
        return apply(frame,plan)

    with TemporaryDirectory() as temp, patch.object(race_strategy,"apply_strategy",inspect):
        store = audit.RacePlanStore(temp)
        view = audit.AdvisorView(store, directions=True)
        audit.server.app.state.advisor = store
        game = ReplayPitSync()
        radio = Announcements()
        laps = {}
        predictions = {}
        limits = {}
        for t in ticks(stream.duration_ms):
            game.elapsed = t
            raw = stream.advance(t)
            row["ticks"] += 1
            if not race:
                continue
            me = player(raw)
            if not me or raw.get("spectating") or raw.get("sessionType") not in RACES:
                continue
            raw["ageMs"] = 0
            if raw.get("paused"):
                if me["result"] in (3, 4, 5, 6, 7) and (
                    t == stream.duration_ms or not row.get("terminal")
                ):
                    view.render(raw, pit_ms=stream.pit_loss_ms)
                    row["terminal"] = True
                continue
            if not view.weekend:
                seed(view, raw, m["startedMs"], stream.pit_loss_ms)
            for car in raw["cars"]:
                limits.setdefault((raw["epoch"], car["slot"]), car["lap"])
            game.observe(raw)
            frame = view.render(raw, pit_ms=stream.pit_loss_ms)
            if not frame:
                continue
            row["steps"] += 1
            lap = me["lap"]
            comparison = frame.get("decisionComparison") or {}
            if frame.get("candidateSearch") and (
                comparison.get("rivalResponses") or comparison.get("responseRejected")
                or frame.get("neutralResponseCheck")
            ):
                row["reactionReviews"].append({
                    "t": t, "tick": raw["timingFrame"], "epoch": raw["epoch"], "lap": lap,
                    "flag": frame.get("flag"), "hold": comparison.get("holdStops"),
                    "candidate": comparison.get("attackStops"), "change": comparison.get("change"),
                    "case": comparison.get("rivalResponses"),
                    "rejected": comparison.get("responseRejected", []),
                    "neutral": frame.get("neutralResponseCheck"),
                })
            neutral = frame.get("neutralDelayCheck")
            if frame.get("candidateSearch") and (
                comparison.get("delayOptions") or neutral
            ):
                row["delayReviews"].append(
                    {
                        "t": t,
                        "tick": raw["timingFrame"],
                        "epoch": raw["epoch"],
                        "lap": lap,
                        "flag": frame.get("flag"),
                        "options": comparison.get("delayOptions", 0),
                        "exposed": comparison.get("exposedOptions", 0),
                        "risk": comparison.get("delayRisk"),
                        "without": comparison.get("withoutDelay"),
                        "attackId": comparison.get("attackId"),
                        "change": comparison.get("change"),
                        "thresholdMs": comparison.get("thresholdMs"),
                        "neutral": neutral,
                    }
                )
            if frame.get("forecast") and me["result"] == 2 and not me["pit"]:
                row["priced"] += 1
                if (raw["epoch"], lap) not in laps:
                    laps[raw["epoch"], lap] = record_lap(frame, raw, me, t)
                record_rivals(predictions, raw, frame, t)
                if (
                    any(
                        not valid_cost(p, lap, raw["totalLaps"])
                        for p in frame["forecast"]["plans"]
                    )
                    and len(row["errors"]) < 20
                ):
                    row["errors"].append([t, lap, "cost or laps"])
            if frame.get("autoUpdate") or frame.get("stintCheckpoint"):
                frame = view.render(raw, pit_ms=stream.pit_loss_ms)
                if audit.server.apply_direction_update(raw, frame, sync=game):
                    after = view.render(raw, pit_ms=stream.pit_loss_ms)
                    fc = frame.get("forecast") or {}
                    row["commits"].append(
                        {
                            "t": t,
                            "lap": lap,
                            "clock": me["currentMs"],
                            "wx": raw["weather"],
                            "epoch": raw["epoch"],
                            "dist": me["distance"],
                            "length": raw["length"],
                            "position": me["position"],
                            "visits": me.get("pitStops"),
                            "restartServices": frame.get("restartServices"),
                            "tyre": me.get("compound"),
                            "life": frame.get("fittedLife"),
                            "tactic": fc.get("tactic"),
                            "reason": frame.get("updateReason"),
                            "revision": after.get("planRevision"),
                            "action": after.get("decisionAction"),
                            "entry": frame.get("pitApproach"),
                            "condition": frame.get("conditionalPit"),
                            "shadow": frame.get("shadow"),
                            "candidates": frame.get("candidateSearch"),
                            "comparison": frame.get("decisionComparison"),
                            "weatherReview": frame.get("weatherReview"),
                            "served": frame.get("stintCheckpoint"),
                            "stops": after.get("acceptedStops"),
                            "hold": frame.get("acceptedFinishPosition"),
                            "after": after.get("acceptedFinishPosition"),
                            "was": frame.get("acceptedStops"),
                            "measured": frame.get("measuredWearLife"),
                            "metrics": frame.get("decisionMetrics"),
                        }
                    )
                    context = {**raw, "requiredTyres": frame.get("requiredTyres", ())}
                    if view.grid_kind:
                        context["raceKind"] = view.grid_kind
                    if not frame.get("stintCheckpoint") and not legal_finish(
                        context,
                        strategy_restart.with_history(me, after.get("restartServices")),
                        after["acceptedStops"],
                    ):
                        row["errors"].append([t, lap, "rule"])
                    if audit.server.apply_direction_update(raw, after, sync=game):
                        row["errors"].append([t, lap, "duplicate commit"])
                    frame = after
            audit.server.reconcile_next_tyre(game, raw, frame)
            queue = game.status(raw)
            if (
                queue
                and queue["phase"] == "simulated"
                and frame.get("acceptedStops")
                and queue["revision"] == frame.get("planRevision")
                and not (
                    frame.get("pendingPitReview")
                    or frame.get("awaitingStint")
                    or frame.get("autoUpdate")
                )
                and not (frame.get("pitApproach") or {}).get("late")
                and frame["mode"] == "race"
                and len(row["errors"]) < 20
                and queue["target"] != frame["acceptedStops"][0]["tyre"]
            ):
                row["errors"].append([t, lap, "MFD target mismatch"])
            store.trace.observe(frame, queue, raw=raw, origin="replay", elapsed=t)
            before = len(radio.links)
            radio.observe(t, frame)
            if len(radio.links) > before and frame.get("planRevision"):
                store.trace.radio(
                    strategy_trace.context(frame), "simulated", radio.messages[-1][1][2]
                )
        if race and raw.get("cars") and raw.get("track") is not None:
            review = strategy_review.stored_review(store.path, raw)
            row["review"] = review
            revisions = {d["revision"] for d in row["commits"]}
            for decision in (review or {}).get("changes", ()):
                if decision["revision"] not in revisions:
                    row["errors"].append([decision["revision"], "unknown revision"])
                if decision["finishError"] is not None and not decision["matched"]:
                    row["errors"].append([decision["revision"], "unobserved result"])
        row.update(
            alerts=radio.messages,
            rejoinShadow=store.trace.rejoin.replay,
            laneUpdates=store.trace.rejoin.lane_updates,
            radioLinks=radio.links,
            mfdRequests=game.requests,
            official=raw.get("finalClassification"),
            outcome=validation.outcome(raw) if race else None,
            finalEpoch=raw.get("epoch"),
            rewindLimits=raw.get("rewindLimits", []),
            finishFuelKg=(player(raw) or {}).get("finishFuelKg") if race else None,
            totalLaps=raw.get("totalLaps"),
            lapStats=list(laps.values()),
            rivalForecasts=len(predictions),
            rivalDigests=list(rival_digests(predictions)),
            matched=matched_laps(laps.values(), raw) if race else [],
            rivals=score_rivals(predictions, limits, raw) if race else [],
            patterns=bool(list((Path(temp) / "rival-patterns").glob("*.json"))),
        )
    return row


def plan_key(d):
    return [d[k] for k in ("epoch", "t", "lap", "stops", "reason", "served")]


def compare(before, after):
    if "manifest" in before and before["manifest"] != after["manifest"]:
        raise ValueError("Changed recording " + after["id"])
    if "ticks" in before and before["ticks"] != after["ticks"]:
        raise ValueError("Changed tick count " + after["id"])
    a = before["commits"]
    b = after["commits"]
    return {
        "id": after["id"],
        "track": after["track"],
        "decisions": [plan_key(d) for d in a] != [plan_key(d) for d in b],
        "ranks": [(c["hold"], c["after"]) for c in a]
        != [(c["hold"], c["after"]) for c in b],
        "radio": after["alerts"] != before["alerts"],
        "before": len(a),
        "after": len(b),
    }


def summary(rows):
    decisions = [c for r in rows for c in r["commits"] if not c.get("served")]
    by_id = {r["id"]: r for r in rows}
    if len({r["model"] for r in rows}) != 1:
        raise ValueError("Engine changed during replay")
    coverage = evaluation.rank_metrics(list(evaluation.prices(by_id, by_id)))
    matches = [m for r in rows for m in r["matched"]]
    rivals = [p for r in rows for p in r["rivals"]]
    timing = [p for p in rivals if p["actual"] is not None]

    def mae(cases):
        return (
            round(mean(abs(p["rank"] - p["actual"]) for p in cases), 4)
            if cases
            else None
        )

    def brier(width, index):
        return (
            round(
                mean(
                    (
                        p["prob"][index] / 100
                        - int(
                            p["actual"] is not None and p["actual"] < p["lap"] + width
                        )
                    )
                    ** 2
                    for p in rivals
                ),
                6,
            )
            if rivals
            else None
        )

    return {
        "core": f125_core.__version__,
        "model": rows[0]["model"],
        "protocol": rows[0]["protocol"],
        "use": "development_replay_only",
        "excludedSeeds": sum(r["excludedSeeds"] for r in rows),
        "observedMAEByRace": coverage["maeByRace"]["trial"],
        "observedSessions": coverage["maeByRace"]["groups"],
        "prePitSessions": coverage["prePit"]["groups"],
        "prePitLastByClass": {
            k: {"stops": v["rows"], "maeByRace": v["trial"]}
            for k, v in coverage["lastByClass"].items()
        },
        "visitClasses": dict(
            Counter(
                p["class"]
                for r in rows
                for p in (r.get("review") or {}).get("pits", [])
            )
        ),
        "files": len(rows),
        "races": sum(r["kind"] in RACES for r in rows),
        "ticks": sum(r["ticks"] for r in rows),
        "steps": sum(r["steps"] for r in rows),
        "priced": sum(r["priced"] for r in rows),
        "finishes": sum(
            (r["official"] or {}).get("status") == 3 for r in rows if r["kind"] in RACES
        ),
        "history": sum(r["patterns"] for r in rows),
        "commits": len(decisions),
        "reasons": dict(Counter(c["reason"] for c in decisions)),
        "checkpoints": sum(len(r["commits"]) for r in rows) - len(decisions),
        "messages": sum(len(r["alerts"]) for r in rows),
        "changeMessages": sum(
            "Our plan has changed." in a[1][-1] for r in rows for a in r["alerts"]
        ),
        "matched": len(matches),
        "mae": mae(matches),
        "prePit": sum(bool(m["stops"]) for m in matches),
        "prePitMae": mae([m for m in matches if m["stops"]]),
        "rivals": len(rivals),
        "withStop": len(timing),
        "withinOne": sum(
            p["at"] is not None and abs(p["actual"] - p["at"]) <= 1 for p in timing
        ),
        "brier": [brier(w, i) for i, w in enumerate((1, 3, 5))],
        "falseHigh": sum(p["actual"] is None and p["prob"][0] >= 70 for p in rivals),
        "errors": sum(len(r["errors"]) for r in rows),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--compare", action="append", type=Path, default=[])
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--recording", action="append")
    parser.add_argument(
        "--as-recorded",
        action="store_true",
        help="Parity check with original manifest seeds and visits. Not eligible for blind validation.",
    )
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    files = sorted(
        (
            p
            for p in audit.LIB.glob("*/manifest.json")
            if not args.recording or p.parent.name in args.recording
        ),
        key=lambda p: (-json.loads(p.read_bytes())["durationMs"], p.parent.name),
    )
    if not files or (args.recording and len(files) != len(set(args.recording))):
        raise SystemExit("Missing inputs")
    rows = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        run = partial(replay, as_recorded=args.as_recorded)
        for i, row in enumerate(pool.map(run, files), 1):
            (args.out / (row["id"] + ".json")).write_text(
                json.dumps(row, ensure_ascii=False), encoding="utf8"
            )
            rows.append(row)
            if i % 20 == 0 or row["errors"]:
                print(i, len(files), row["id"], row["errors"][:1], flush=True)
    result = summary(rows)
    for source in args.compare:
        pairs = []
        for r in rows:
            file = source / (r["id"] + ".json")
            if (
                not file.is_file()
                and r["kind"] not in RACES
                and not (source / "summary.json").exists()
            ):
                continue
            pairs.append(compare(json.loads(file.read_bytes()), r))
        if (
            not args.recording
            and (source / "summary.json").exists()
            and len(pairs)
            != json.loads((source / "summary.json").read_bytes())["files"]
        ):
            raise ValueError("Different replay libraries")
        result[source.name] = {
            k: sum(row[k] for row in pairs) for k in ("decisions", "ranks", "radio")
        }
        with (args.out / ("vs-" + source.name + ".csv")).open(
            "w", encoding="utf-8-sig", newline=""
        ) as f:
            wr = csv.DictWriter(f, fieldnames=pairs[0].keys())
            wr.writeheader()
            wr.writerows(pairs)
    print(json.dumps(result, indent=1))
    (args.out / "summary.json").write_text(
        json.dumps(result, indent=1), encoding="utf8"
    )
    if result["errors"]:
        raise SystemExit("Review failing frames before promotion")


if __name__ == "__main__":
    main()
