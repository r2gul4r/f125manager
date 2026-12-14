"""Isolated immediate rejoin forecasts. Nothing here selects a plan or operates the car."""

import json
import logging
import sqlite3
from contextlib import closing
from time import time_ns

import exit_forecast
import f125_core
import strategy_validation
from live_timing import (
    compound_change_due,
    driver_codes,
    forecast,
    minimum_sets,
    two_dry_required,
)
from practice_sim import player
from strategy_restart import RestartLedger, with_history


def upgrade(db):
    # This evidence belongs to a captured frame, not an accepted plan. In
    # particular, both prices can exist before the first plan is confirmed.
    db.execute("""CREATE TABLE IF NOT EXISTS rejoin_prices(
        recording TEXT NOT NULL, epoch INTEGER NOT NULL, tick INTEGER NOT NULL,
        at_ms INTEGER NOT NULL, issued_ms INTEGER NOT NULL, model TEXT NOT NULL,
        detail TEXT NOT NULL, PRIMARY KEY(recording,epoch,tick)
    ) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS rejoin_lane_prices(
        recording TEXT NOT NULL, epoch INTEGER NOT NULL, tick INTEGER NOT NULL,
        at_ms INTEGER NOT NULL, issued_ms INTEGER NOT NULL, model TEXT NOT NULL,
        detail TEXT NOT NULL, PRIMARY KEY(recording,epoch,tick)
    ) WITHOUT ROWID""")


def _current_price(rival, lap):
    probs = rival.get("probability")
    # A fallback window does not specify a probability for the current lap.
    if (
        rival.get("driverLap") == lap
        and rival.get("stopProbabilities")
        and probs
        and type(probs[0]) is int
        and 0 <= probs[0] <= 100
    ):
        return probs[0]
    return None


class RivalRestarts:
    """Verify each rival's public equipment across red flag and lights out."""

    def __init__(self):
        self.source = None
        self.epoch = None
        self.ledgers = {}
        self.identities = {}

    def update(self, raw, origin):
        key = (
            origin,
            raw.get("recordingId"),
            raw.get("uid"),
            raw.get("format"),
            raw.get("track"),
            raw.get("player"),
        )
        epoch = raw.get("epoch")
        if self.source != key:
            self.ledgers.clear()
            self.identities.clear()
        elif epoch != self.epoch:
            limits = raw.get("rewindLimits") or ()
            target = None
            if (
                self.epoch
                and epoch
                and 1 <= self.epoch < epoch
                and len(limits) == epoch - 1
            ):
                target = min(tick for _, tick in limits[self.epoch - 1 :])
            for ledger in self.ledgers.values():
                ledger.rewind(target)
        self.source, self.epoch = key, epoch
        if not self.ledgers and not any(e[1] == "RDFL" for e in raw.get("events", ())):
            return {}
        verified = {}
        for car in raw.get("cars", ()):
            slot = car["slot"]
            identity = (car.get("teamKey"), car.get("name"))
            if self.identities.get(slot) != identity or not car.get("tyreDataPublic"):
                self.ledgers.pop(slot, None)
            if (
                slot == raw.get("player")
                or not car.get("tyreDataPublic")
                or car.get("result") != 2
                or not car.get("lap")
            ):
                continue
            if slot not in self.ledgers:
                self.ledgers[slot] = RestartLedger()
                self.identities[slot] = identity
            changes = self.ledgers[slot].update(raw, car, None)
            if not changes or car.get("pit") or car.get("driverStatus") in (2, 3):
                continue
            # The ordinary rules remain authoritative. If a later history
            # packet restored the missing set, no second correction is due.
            restored = with_history(car, changes)
            if (
                restored is not car
                and compound_change_due(raw, car)
                and not compound_change_due(raw, restored)
                and all(c["tick"] <= raw["timingFrame"] for c in changes)
            ):
                verified[slot] = changes
        return verified


def _restart_prices(raw, frame, confirmed, loss):
    if not confirmed or raw.get("safety") or raw.get("weather") not in (0, 1, 2):
        return {}
    # This call uses the original car observations. A restart is NOT a
    # peer pit-lane entry, stint-length sample or pit loss measurement.
    cars = sorted(raw["cars"], key=lambda c: c["position"])
    codes = driver_codes(cars)
    rows = [dict(c, code=codes[c["slot"]]) for c in cars]
    me = next(c for c in rows if c["slot"] == raw["player"])
    corrected, _ = forecast(
        raw,
        rows,
        me,
        0,
        (),
        raw.get("pitLossMs") or loss,
        live_life=frame.get("fittedLife"),
        restart_probe={codes[s] for s in confirmed},
    )
    choices = (corrected or {}).get("rivals") or {}
    result = {}
    for car in rows:
        slot = car["slot"]
        if slot in confirmed:
            price = _current_price(choices.get(car["code"]) or {}, car["lap"])
            if price is not None:
                result[slot] = price
    return result


def _prices(raw, rivals, player_slot, lap, mask, restart):
    """Freeze both estimates at the same timing tick. Never edit the forecast."""
    if not rivals:
        return [], [], []
    codes = driver_codes(raw["cars"])
    length = raw.get("length") or 0
    dry = (
        raw["safety"] == 0
        and not raw.get("yellow")
        and raw.get("weather") in (0, 1, 2)
        and two_dry_required(raw)
        and not any(
            0 <= minutes <= 5 and weather >= 3
            for minutes, weather, _ in raw.get("weatherOutlook", ())
        )
    )
    field = []
    observations = []
    for car in raw["cars"]:
        other = car["slot"]
        status = car.get("driverStatus")
        if (
            other == player_slot
            or car.get("result") != 2
            or car.get("pit")
            or status == 2
            or car.get("tyreDataPublic") is False
        ):
            continue
        number = car.get("lap")
        rival = rivals.get(codes[other]) or {}
        price = _current_price(rival, number)
        distance = car.get("distance")
        phase = (
            int(1000 * distance / length)
            if length and distance is not None and 0 <= distance < length
            else -1
        )
        if price is not None and number:
            observations.append((other, number, price, phase, status))
        # Out laps can confirm a previous visit but do not get a new hazard.
        if (
            dry
            and car.get("tyreDataPublic")
            and status in (1, 3, 4)
            and car.get("teamKey")
            and car.get("compound") in (16, 17, 18)
            and car.get("age") is not None
            and car.get("stints")
            and not car.get("servePenalty")
            and not car.get("invalid")
            and number
        ):
            probs = rival.get("probability") or ()
            field.append(
                {
                    "slot": other,
                    "team": car["teamKey"],
                    "lap": number,
                    "age": car["age"],
                    "compound": car["compound"],
                    "stops": car.get("pitStops", 0),
                    "stints": car["stints"],
                    "excluded": [
                        *car.get("neutralStops", ()),
                        *car.get("exceptionalStops", ()),
                    ],
                    "price": price if status != 3 else None,
                    "within_three": probs[1]
                    if len(probs) >= 2
                    and type(probs[1]) is int
                    and 0 <= probs[1] <= 100
                    else None,
                    "wear_life": (rival.get("trend") or {}).get("wearLife"),
                }
            )
    estimates = {}
    if field:
        estimates = {
            slot: (pct, flags, recent, seen)
            for slot, pct, flags, recent, seen in f125_core.rival_entry_probabilities(
                field, raw["totalLaps"], minimum_sets(raw) == 1
            )
        }
    prices, changes, samples = [], [], []
    for slot, number, prior, phase, status in observations:
        pct, flags, recent, seen = estimates.get(slot, (prior, 0, 0, 0))
        if slot in restart:
            pct, flags, recent, seen = restart[slot], 8, 0, 0
        if lap == number and mask & (1 << slot):
            prices.append((slot, pct))
            if prior != pct:
                changes.append((slot, prior, flags, recent, seen))
        if status in (1, 4) and 0 < number < raw["totalLaps"]:
            samples.append((slot, number, phase, prior, pct, flags, recent, seen))
    return prices, changes, samples


def quote(raw, frame, elapsed, confirmed=None):
    """Only prices inside the native reversal mask affect the projection."""
    exposure = raw.get("rejoinExposure")
    baseline = raw.get("boxNowPosition")
    if not exposure or baseline is None or elapsed is None or elapsed < 0:
        return None
    tick, slot, lap, safety, loss, mask = exposure
    me = player(raw)
    if (
        raw.get("paused")
        or raw.get("spectating")
        or raw.get("handoff")
        or raw.get("sessionType") not in (15, 16, 17, 19, 20)
        or not me
        or me["slot"] != slot
        or me.get("result") != 2
        or me.get("pit")
        or not 0 < lap < raw["totalLaps"]
        or me.get("lap") != lap
        or raw.get("safety") != safety
        or safety not in (0, 1, 2)
        or not 0 < loss <= 120_000
        or frame.get("mode") != "race"
        or frame.get("raceFinished")
        or frame.get("session") != f"{raw['uid']}/{raw['epoch']}"
        or frame.get("lap") != lap
        or frame.get("strategyTick") != tick
        or raw.get("timingFrame") != tick
        or frame.get("boxNowPosition") != baseline
    ):
        return None
    fc = frame.get("forecast") or {}
    rivals = fc.get("rivals") or {}
    restart = _restart_prices(raw, frame, confirmed, loss) if rivals else {}
    prices, changes, samples = _prices(raw, rivals, slot, lap, mask, restart)
    reactions = []
    if fc.get("reactionNow"):
        codes = driver_codes(raw["cars"])
        field = {codes[c["slot"]]: c for c in raw["cars"]}
        for code, gap, paths in fc["reactionNow"]:
            car = field.get(code)
            if (not car or car.get("lap") != lap or not car.get("tyreDataPublic")
                    or car.get("pit") or not car.get("stints")):
                continue
            prior = [s for s in car["stints"] if s[0] < 255]
            reactions.append((car["slot"], gap, paths, prior, car["compound"]))
    median, mean, interval, mass = f125_core.rejoin_projection(baseline, mask, prices)
    return {
        "t": elapsed,
        "tick": tick,
        "epoch": raw["epoch"],
        "lap": lap,
        "slot": slot,
        "safety": safety,
        "lossMs": loss,
        "base": baseline,
        "mask": mask,
        "prices": prices,
        **({"reactionNow": reactions} if reactions else {}),
        "entryChanges": changes,
        "entrySamples": samples,
        "projected": median,
        "mean": round(mean, 6),
        "range": interval,
        "gainMass": [round(p, 9) for p in mass],
    }


class Observer:
    """One writer in the existing worker. No forecast enters the planning frame."""

    def __init__(self, path):
        self.path = path
        self.last = None
        self.replay = []
        self.lane_updates = []
        self.timer = exit_forecast.Timer()
        self.latest_exit = None
        self._published = None
        self._approach = None
        self.dropped = 0
        self.sampled = set()
        self.restarts = RivalRestarts()

    def delay_preview(self, raw):
        """An extra two seconds is conditional, not a forecast of an incident."""
        current = self._approach
        if (
            not current
            or raw.get("paused")
            or raw.get("handoff")
            or raw.get("spectating")
        ):
            return None
        key, tick, clock, lap, normal, slower = current
        now, frame = raw.get("laneClockMs"), raw.get("timingFrame")
        me = player(raw)
        if (
            key != exit_forecast.context(raw, "live")
            or now is None
            or frame is None
            or frame < tick
            or not 0 <= now - clock <= 1200
            or not me
            or me.get("pit")
            or me.get("result") != 2
            or me.get("lap") != lap
        ):
            return None
        return {"lap": lap, "normal": normal, "plusTwo": slower, "tick": tick}

    def in_lane(self, raw):
        """Read-only display. Neither a stale price nor a prior stop may carry over."""
        snapshot = self._published
        if (
            not snapshot
            or raw.get("paused")
            or raw.get("handoff")
            or raw.get("spectating")
        ):
            return None
        key, tick, clock, elapsed, rank, recovered = snapshot
        now, frame = raw.get("laneClockMs"), raw.get("timingFrame")
        if (
            key != exit_forecast.context(raw, "live")
            or now is None
            or frame is None
            or frame < tick
            or not 0 <= now - clock <= 1200
        ):
            return None
        me = player(raw)
        if not me or not me.get("pit") or me.get("result") != 2:
            return None
        current = exit_forecast.progress(me)
        if (
            not current
            or current[0] < elapsed
            or abs((now - clock) - (current[0] - elapsed)) > 350
        ):
            return None
        # These two clocks are observations. The rank alone is predicted.
        _, work, released, holds = current
        return {
            "rank": rank,
            "workMs": work or None,
            "released": released,
            "holdMs": sum(holds) if holds is not None else None,
            "recovered": recovered,
            "tick": tick,
        }

    def observe(self, raw, frame, origin, elapsed):
        live = origin == "live"
        recording = raw.get("recordingId")
        if (live and not recording) or origin not in ("live", "replay"):
            return
        key = (
            origin,
            recording,
            raw.get("uid"),
            raw.get("epoch"),
            raw.get("timingFrame"),
        )
        if key == self.last:
            return
        try:
            confirmed = self.restarts.update(raw, origin)
            at = raw.get("timingMs") if live else elapsed
            row = quote(raw, frame, at, confirmed)
            odds = {s[0]: s[4] for s in row["entrySamples"]} if row else {}
            if row:
                odds.update(row["prices"])
            lane = self.timer.update(raw, frame, origin, at, row, odds)
            self.latest_exit = (row or lane or {}).get("exitOrder")
            if live:
                self._published = None
                self._approach = None
                if row and self.latest_exit:
                    probes = self.latest_exit["delayRisk"]["probes"]
                    self._approach = (
                        self.timer.key,
                        row["tick"],
                        self.latest_exit["clock"],
                        row["lap"],
                        probes[0][0],
                        probes[2][0],
                    )
                if lane and not lane.get("gapRecovery"):
                    p = lane["exitOrder"]
                    self._published = (
                        self.timer.key,
                        lane["tick"],
                        p["clock"],
                        p["elapsed"],
                        p["rank"],
                        bool(self.timer.anchor and self.timer.anchor.recovered),
                    )
            if lane:
                if self.last is None or self.last[:-1] != key[:-1]:
                    self.sampled.clear()
                self.last = key
                if live:
                    self.save(recording, lane, in_lane=True)
                else:
                    self.lane_updates.append(lane)
            if row is None:
                return
            if self.last is None or self.last[:-1] != key[:-1]:
                self.sampled.clear()
            self.last = key
            # Keep the first price per driver lap and the first one in
            # its final third. Do not scan forward for a better sample.
            probes = []
            for sample in row.pop("entrySamples"):
                slot, lap, phase = sample[:3]
                first, late = (slot, lap, 0), (slot, lap, 1)
                if first not in self.sampled or (
                    phase >= 667 and late not in self.sampled
                ):
                    probes.append(sample)
                    self.sampled.add(first)
                    if phase >= 667:
                        self.sampled.add(late)
            if probes:
                row["entrySamples"] = probes
                if changes := [c for s in probes if s[5] == 8 for c in confirmed[s[0]]]:
                    row["entryRestarts"] = changes
            if not row["entryChanges"]:
                del row["entryChanges"]
            if not live:
                self.replay.append(row)
                return
            self.save(recording, row, in_lane=False)
        except (
            sqlite3.Error,
            OSError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
        ) as exc:
            if not live:
                raise
            self.dropped += 1
            if self.dropped == 1:
                logging.getLogger(__name__).warning(
                    "Rejoin observation skipped: %s", exc
                )

    def save(self, recording, row, *, in_lane):
        # Lane updates must never replace a strictly pre-entry price.
        model = strategy_validation.model_id()
        detail = json.dumps(row, separators=(",", ":"), allow_nan=False)
        table = "rejoin_lane_prices" if in_lane else "rejoin_prices"
        with closing(sqlite3.connect(self.path, timeout=0.01)) as db, db:
            db.execute(
                f"""INSERT OR IGNORE INTO {table}
                (recording,epoch,tick,at_ms,issued_ms,model,detail) VALUES(?,?,?,?,?,?,?)""",
                (
                    recording,
                    row["epoch"],
                    row["tick"],
                    row["t"],
                    time_ns() // 1_000_000,
                    model,
                    detail,
                ),
            )
