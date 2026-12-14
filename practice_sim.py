"""Opt-in player race simulations. Wheel arrays in saved laps use UDP order (RL, RR, FL, FR)."""

import sqlite3
from collections import defaultdict, deque
from copy import deepcopy
from statistics import mean, median, pstdev
from time import monotonic

from live_timing import COMPOUNDS, surface_for
from practice_programmes import mode_id, weekend_key


def fp_input(raw):
    """Session-only packets can arrive before the player's first LapData in the garage."""
    identity = raw.get("sessionIdentity")
    if (
        raw.get("cars")
        or not identity
        or "fpSessionFrame" not in raw
        or identity[4] not in range(1, 5)
    ):
        return raw
    return {
        **raw,
        "seasonLink": identity[1],
        "weekendLink": identity[2],
        "track": identity[3],
        "sessionType": identity[4],
        "timingFrame": raw["fpSessionFrame"],
        "fpMenu": True,
    }


def can_arm(raw):
    if raw.get("fpMenu"):
        return (raw.get("fpSessionAgeMs") or 0) < 3000
    age = raw.get("ageMs")
    return garage(player(raw)) and (
        age is not None
        and age < 2000
        or raw.get("fpSessionAgeMs", 99999) is not None
        and raw.get("fpSessionAgeMs", 99999) < 3000
    )


def meeting(raw):
    key = weekend_key(raw)
    if key:
        return key
    if raw.get("weekendLink") and mode_id(raw) not in (None, 27, 79):
        return f"{raw.get('format')}/{mode_id(raw)}/0/{raw['weekendLink']}/{raw.get('track')}"
    # No shared weekend identity: retain the session's own report only.
    return f"session/{raw.get('format')}/{raw.get('uid')}"


def player(raw):
    return next(
        (c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), None
    )


def garage(car):
    return (
        car is not None
        and car.get("speed") == 0
        and (car.get("pit") or car.get("driverStatus") == 0)
    )


def boundary(raw, car):
    return {
        "clock": raw.get("fpClock"),
        "frame": raw["timingFrame"],
        "lapTimeMs": car.get("currentMs"),
        "fuel": car.get("fuelKg") if raw.get("fpStatusFresh") else None,
        "wear": car.get("wheelWear") if raw.get("fpDamageFresh") else None,
        "temps": car.get("surfaceTemps") if raw.get("fpTelemetryFresh") else None,
        "compound": car.get("compound"),
        "age": car.get("age"),
        "set": car.get("fittedSetIndex"),
        "weather": raw.get("weather"),
        "trackTemp": raw.get("trackTemp"),
        "airTemp": raw.get("airTemp"),
    }


def gap_ahead(raw, car):
    """Approximate on-track time headway. FP leaderboard intervals are qualifying gaps."""
    length, distance, speed = raw.get("length"), car.get("distance"), car.get("speed")
    if not length or distance is None or not speed or speed < 30:
        return None
    distances = [
        (r["distance"] - distance) % length
        for r in raw["cars"]
        if r["slot"] != car["slot"]
        and r.get("result") == 2
        and not r.get("pit")
        and r.get("driverStatus") in (1, 2, 3, 4)
        and r.get("distance") is not None
    ]
    return min(distances) * 3.6 / speed if distances else None


def completed_lap(row):
    if "completed" in row:
        return row["completed"]
    # Previous records kept the numbered finish time even when the opening
    # fuel sample was late. An out lap can carry a time as well.
    approach = {"out lap", "pit lane"}.intersection(row.get("reasons", ()))
    return bool(row.get("ms")) and (row.get("lineStart") or not approach)


def usable_lap(row):
    # Older DDU records stored otherwise valid traffic laps with used=False.
    if row.get("completed") is False or {
        "partial lap",
        "pit lane",
        "in lap",
        "out lap",
    }.intersection(row.get("reasons", ())):
        return False
    return row["used"] or row.get("reasons") == ["traffic"]


def channels(row):
    """Keep a valid line-to-line channel when a different packet was lost."""
    if (
        not completed_lap(row)
        or row.get("historyOnly")
        or row.get("pitSeen")
        or row.get("invalidSeen")
    ):
        return set()
    reasons = set(row.get("reasons", ()))
    if reasons - {"traffic", "incomplete measurements"}:
        return set()
    if not usable_lap(row) and not (
        "incomplete measurements" in reasons and row.get("lineStart")
    ):
        return set()
    valid = set()
    if 0 < (row.get("fuelKg") or 0) < 10:
        valid.add("fuel")
    wear = row.get("deltaWear") or ()
    if (
        len(wear) == 4
        and all(v is not None and 0 <= v <= 100 for v in wear)
        and any(wear)
    ):
        valid.add("wear")
    # A position change or a carried-over lap clock alone cannot validate
    # an entire lap with stale status AND damage. Require a moving channel
    # or an independently confirmed session-history time.
    if (valid or row.get("historyConfirmed")) and 30000 <= (
        row.get("ms") or 0
    ) <= 600000:
        valid.add("pace")
    return valid


def summarize(rows):
    samples = [(r, channels(r)) for r in rows]
    fuel = [r["fuelKg"] for r, c in samples if "fuel" in c]
    pace = [r["ms"] for r, c in samples if "pace" in c]
    wear = [mean(r["deltaWear"]) for r, c in samples if "wear" in c]
    return {
        "lapsUsed": sum(len(c) == 3 for _, c in samples),
        "total": sum(bool(completed_lap(r)) for r in rows),
        "fuelLaps": len(fuel),
        "paceLaps": len(pace),
        "wearLaps": len(wear),
        "kgPerLap": mean(fuel) if fuel else None,
        "fuelSd": pstdev(fuel) if fuel else None,
        "paceMs": round(mean(pace)) if pace else None,
        "wearPct": mean(wear) if wear else None,
    }


class RaceSim:
    def __init__(self, store):
        self.store = store
        self.identity = self.tick = self.run = self.open = self.last = None
        self.pending = []
        self.checkpoints = deque(maxlen=2400)
        self.retry_at = 0.0
        self.phase = "idle"
        self.await_garage_exit = False
        self.rows = []

    @property
    def active(self):
        return self.phase in ("armed", "running")

    def sync(self, raw):
        identity = (meeting(raw), str(raw.get("uid")), raw.get("epoch", 0))
        if self.identity == identity:
            return
        resume = None
        rewind = raw.get("rewindLimits")
        if (
            rewind
            and self.identity
            and self.identity[:2] == identity[:2]
            and raw.get("sessionType") in range(1, 5)
        ):
            target = rewind[-1][1]
            # A branch can rewind an active run, or reopen one already completed.
            prior = self.run if self.active else self.last
            if (
                self.identity
                and self.identity[:2] == identity[:2]
                and prior
                and prior["start"] <= target
                and (self.active or target < prior["endFrame"])
            ):
                restored = self.rows if self.active else prior["laps"]
                resume = (
                    {
                        k: prior[k]
                        for k in (
                            "source",
                            "programme",
                            "session",
                            "start",
                            "compound",
                            "firstLap",
                            "weather",
                        )
                        if k in prior
                    },
                    [r for r in restored if r["end"]["frame"] <= target],
                    self.phase == "armed",
                )
            self.store.rewind(identity[0], identity[1], target)
        self.identity, self.tick, self.run, self.open, self.last = (
            identity,
            None,
            None,
            None,
            None,
        )
        self.rows, self.phase = [], "idle"
        if not resume:
            self.checkpoints.clear()
        if resume:
            while self.checkpoints and (
                self.checkpoints[-1][0] > target
                or (
                    raw.get("fpClock") is not None
                    and self.checkpoints[-1][1]["lastClock"] is not None
                    and self.checkpoints[-1][1]["lastClock"] > raw["fpClock"]
                )
            ):
                self.checkpoints.pop()
            if self.checkpoints:
                self.open = deepcopy(self.checkpoints[-1][1])
            self.run, self.rows, armed = resume
            self.run["epoch"] = identity[2]
            self.left_lane = False
            self.phase = "armed" if armed else "running"
        elif raw.get("sessionType") in range(1, 5):
            old = self.store.manual_results(identity[0], 2**63 - 1)
            self.last = next((r for r in old if r["session"] == identity[1]), None)
            if self.last:
                self.phase = "complete"

    def arm(self, raw, session):
        if (
            raw.get("sessionType") not in range(1, 5)
            or raw.get("spectating")
            or raw.get("handoff")
            or not can_arm(raw)
            or session != f"{raw.get('uid')}/{raw.get('epoch', 0)}"
        ):
            raise ValueError("Start Race Sim in the live practice garage")
        self.sync(raw)
        if self.active:
            return
        self.checkpoints.clear()
        self.phase, self.rows = "armed", []
        self.await_garage_exit = raw.get("fpMenu", False)
        self.run = {
            "source": "ddu",
            "programme": "race",
            "session": self.identity[1],
            "epoch": self.identity[2],
            "start": raw["timingFrame"],
        }

    def observe(self, raw):
        self.flush()
        if not raw.get("uid") or raw.get("handoff") or raw.get("paused"):
            return
        if raw.get("sessionType") is None:
            return
        self.sync(raw)
        if not self.active:
            return
        if raw.get("spectating") or raw["sessionType"] not in range(1, 5):
            self.phase, self.open, self.run = "idle", None, None
            return
        car = player(raw)
        tick = raw.get("timingFrame")
        if (
            car is None
            or tick is None
            or (self.phase == "armed" and tick < self.run["start"])
            or raw.get("ageMs", 0) is None
            or raw.get("ageMs", 0) > 1500
            or (self.tick is not None and tick <= self.tick)
            or (
                self.open
                and self.open["lastClock"] is not None
                and raw.get("fpClock") is not None
                and raw["fpClock"] < self.open["lastClock"]
            )
        ):
            return
        self.tick = tick
        if self.phase == "armed":
            if garage(car) or car.get("driverStatus") == 3:
                self.await_garage_exit = False
            elif (
                self.await_garage_exit
                and not car.get("pit")
                and car.get("driverStatus") not in (1, 4)
            ):
                self.phase, self.run = "idle", None
                return
            if (
                garage(car)
                or car.get("driverStatus") not in (1, 2, 3, 4)
                or (car.get("pit") and not car.get("speed"))
            ):
                return
            self.phase = "running"
            self.run.update(
                compound=car.get("compound"),
                firstLap=car["lap"],
                weather=raw.get("weather"),
            )
            self.left_lane = not car.get("pit")
        if not car.get("pit") and not garage(car):
            self.left_lane = True
        returned = self.left_lane and garage(car)
        if self.open is not None and self.open["lap"] != car["lap"]:
            prev = self.open
            crossed = (
                car["lap"] == prev["lap"] + 1 and car.get("currentMs", 99999) <= 1250
            )
            self.close(raw, car, crossed)
            # A discontinuity has no fuel or wear boundaries. Wait for the
            # numbered SessionHistory packet, which can arrive after LapData.
            for number in range(max(1, prev["lap"] + 1), car["lap"]):
                self.rows.append(
                    {
                        "lap": number,
                        "ms": None,
                        "sectors": [],
                        "completed": False,
                        "historyOnly": True,
                        "lineStart": False,
                        "used": False,
                        "fuelKg": None,
                        "deltaWear": None,
                        "start": {"compound": None},
                        "end": {"frame": tick, "wear": None},
                        "reasons": ["missing telemetry"],
                    }
                )
            self.fill_missing_times(car)
            self.begin(raw, car, crossed)
        elif self.open is None:
            self.begin(raw, car, False)
        # A flying start crosses the line without advancing the game's lap number.
        # Discard the untimed approach and take new fuel and tyre baselines here.
        elif (
            self.open.get("beforeLine")
            and not self.open["lineStart"]
            and car.get("distance") is not None
            and 0 <= car["distance"] <= 200
            and car.get("currentMs", 99999) <= 1250
            and car.get("driverStatus") in (1, 4)
            and not car.get("pit")
            and raw.get("fpClock") is not None
            and self.open["lastClock"] is not None
            and 0 <= raw["fpClock"] - self.open["lastClock"] <= 2
        ):
            self.begin(raw, car, True)
        if not returned:
            self.sample(raw, car)
            self.checkpoints.append((tick, deepcopy(self.open)))
        if returned:
            self.close(raw, car, False)
            self.fill_missing_times(car)
            self.finish(raw, car)

    def begin(self, raw, car, line):
        history = car.get("history", ())
        self.open = {
            "lap": car["lap"],
            "start": boundary(raw, car),
            "lineStart": line,
            "timedOnTrack": False,
            "historyAtStart": history[car["lap"] - 1][0]
            if 0 < car["lap"] <= len(history)
            else None,
            "reasons": set(),
            "gapAheadMinS": None,
            "trafficSeconds": 0.0,
            "samples": 0,
            "pitSeen": False,
            "invalidSeen": False,
            "weatherSeen": set(),
            "tempMin": None,
            "tempMax": None,
            "lastClock": None,
            "sectors": [0, 0],
        }

    def sample(self, raw, car):
        r = self.open
        clock = raw.get("fpClock")
        dt = (
            clock - r["lastClock"]
            if clock is not None and r["lastClock"] is not None
            else 0
        )
        r["lastClock"] = clock
        r["beforeLine"] = (
            car.get("driverStatus") == 3 or (car.get("distance") or 0) < 0
        ) and car.get("currentMs") == 0
        if dt > 2 or dt < 0:
            r["reasons"].add("telemetry gap")
        r["samples"] += 1
        if (
            not car.get("pit")
            and car.get("driverStatus") in (1, 2, 4)
            and car.get("currentMs", 0) > 0
        ):
            r["timedOnTrack"] = True
        r["pitSeen"] |= bool(car.get("pit"))
        r["invalidSeen"] |= bool(car.get("invalid"))
        r["weatherSeen"].add(raw.get("weather"))
        for value, reason in [
            (car.get("invalid"), "invalid"),
            (car.get("pit"), "pit lane"),
            (car.get("driverStatus") == 3, "out lap"),
            (car.get("driverStatus") == 2, "in lap"),
            (raw.get("safety") or car.get("flag") in (3, 4), "flag"),
        ]:
            if value:
                r["reasons"].add(reason)
        if car.get("splits"):
            for i, v in enumerate(car["splits"][:2]):
                if v:
                    r["sectors"][i] = v
        gap = gap_ahead(raw, car)
        if gap is not None:
            prev = r["gapAheadMinS"]
            r["gapAheadMinS"] = round(min(gap, prev) if prev is not None else gap, 3)
            if gap < 1.0 and 0 < dt <= 2:
                r["trafficSeconds"] += dt
        temps = car.get("surfaceTemps") if raw.get("fpTelemetryFresh") else None
        if temps:
            for key, func in [("tempMin", min), ("tempMax", max)]:
                r[key] = [func(a, b) for a, b in zip(r[key] or temps, temps)]

    def close(self, raw, car, crossed):
        r, self.open = self.open, None
        end = boundary(raw, car)
        start, reasons = r["start"], r["reasons"]
        r["end"] = end
        last_clock = r.pop("lastClock")
        r.pop("beforeLine", None)
        if (
            crossed
            and last_clock is not None
            and end["clock"] is not None
            and end["clock"] - last_clock > 2
        ):
            reasons.add("telemetry gap")
        if not crossed or not r["lineStart"]:
            reasons.add("partial lap")
        if (
            start["compound"] != end["compound"]
            or (
                start["set"] is not None
                and end["set"] is not None
                and start["set"] != end["set"]
            )
            or (
                start["age"] is not None
                and end["age"] is not None
                and end["age"] < start["age"]
            )
        ):
            reasons.add("set change")
        if start["compound"] not in COMPOUNDS:
            reasons.add("unknown tyre")
        if len(r["weatherSeen"] | {end["weather"]}) != 1 or start[
            "weather"
        ] not in range(6):
            reasons.add("weather change")
        fuel = (
            None
            if not crossed or not r["lineStart"] or None in (start["fuel"], end["fuel"])
            else start["fuel"] - end["fuel"]
        )
        wear = (
            [e - s for s, e in zip(start["wear"], end["wear"])]
            if start["wear"] and end["wear"]
            else None
        )
        # LapData can arrive late after the line. The lap time still belongs to
        # the completed lap, but its late fuel and wear readings are not endpoints.
        advanced = car.get("lap", 0) > r["lap"]
        ms = car.get("lastMs") if car.get("lap") == r["lap"] + 1 else None
        sectors = r["sectors"] + [0]
        hist = car.get("history", [])
        history_at_start = r.pop("historyAtStart")
        garage_finish = False
        if 0 < r["lap"] <= len(hist):
            hist_ms, splits, valid = hist[r["lap"] - 1]
            # Instant garage return can leave the last on-track lap number
            # frozen. A new full three-sector result still proves its finish.
            garage_finish = (
                garage(car)
                and not r["pitSeen"]
                and hist_ms != history_at_start
                and hist_ms > 0
                and len(splits) == 3
                and all(splits)
                and abs(sum(splits) - hist_ms) <= 3
            )
            if (advanced or garage_finish) and hist_ms and (not ms or hist_ms == ms):
                ms = hist_ms
                sectors = list(splits)
                r["historyConfirmed"] = bool(valid & 1)
                if not valid & 1:
                    r["invalidSeen"] = True
                    reasons.add("invalid")
        if ms and all(sectors[:2]) and not sectors[2]:
            sectors[2] = max(0, ms - sum(sectors[:2]))
        if (
            not ms
            or not 30000 <= ms <= 600000
            or fuel is None
            or fuel <= 0
            or not wear
            or min(wear) < 0
        ):
            reasons.add("incomplete measurements")
        timed = r["lineStart"] or r["timedOnTrack"]
        finished = (advanced or garage_finish) and timed and not r["pitSeen"]
        if garage(car):
            finished = timed and garage_finish
        elif car.get("pit"):
            # Pit entry can advance the game counter without a racing finish.
            finished = (
                finished and 0 < r["lap"] <= len(hist) and bool(hist[r["lap"] - 1][0])
            )
        r.update(
            completed=finished,
            ms=ms,
            sectors=sectors,
            deltaWear=wear,
            fuelKg=fuel,
            used=finished and not reasons,
            weatherSeen=sorted(w for w in r["weatherSeen"] if w is not None),
            reasons=sorted(reasons),
        )
        self.rows.append(r)

    def fill_missing_times(self, car):
        history = car.get("history", ())
        for row in self.rows:
            number = row["lap"]
            if (
                row["ms"]
                or not 0 < number <= len(history)
                or not (row.get("completed") or row.get("historyOnly"))
            ):
                continue
            ms, sectors, valid = history[number - 1]
            if not ms:
                continue
            row.update(
                completed=True,
                ms=ms,
                sectors=list(sectors),
                historyConfirmed=bool(valid & 1),
            )
            reasons = set(row["reasons"])
            if not valid & 1:
                reasons.add("invalid")
                row["invalidSeen"] = True
            wear = row["deltaWear"]
            if (
                30000 <= ms <= 600000
                and (row["fuelKg"] or 0) > 0
                and wear
                and min(wear) >= 0
            ):
                reasons.discard("incomplete measurements")
            row.update(used=not reasons, reasons=sorted(reasons))

    def finish(self, raw, car):
        result = dict(
            self.run,
            endFrame=raw["timingFrame"],
            lastLap=car["lap"],
            laps=self.rows,
            **summarize(self.rows),
        )
        self.pending.append((self.identity, self.run["start"], result))
        self.phase, self.last, self.run = "complete", result, None
        self.flush()

    def flush(self):
        if not self.pending or monotonic() < self.retry_at:
            return
        identity, start, result = self.pending[0]
        try:
            self.store.record(*identity, start, result)
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            self.retry_at = monotonic() + 1
        else:
            self.pending.pop(0)

    def view(self, raw):
        self.sync(raw)
        result = self.run if self.active else self.last
        rows = self.rows if self.active else (result or {}).get("laps", [])
        return dict(
            phase=self.phase,
            canStart=bool(can_arm(raw) and not self.active),
            compound=COMPOUNDS.get((result or {}).get("compound")),
            points=[
                {
                    "lap": r["lap"],
                    "used": usable_lap(r),
                    "fuel": r["fuelKg"],
                    "ms": r["ms"],
                    "life": 100 - mean(r["end"]["wear"]) if r["end"]["wear"] else None,
                }
                for r in rows
                if completed_lap(r)
            ],
            **summarize(rows),
        )


def pace_sample(rows):
    """Separate tyre age and fuel only with repeat runs at comparable ages."""
    clear = [r for r in rows if not r.get("trafficSeconds")]
    selected = clear if len(clear) >= 2 else rows
    effects = []
    for i, a in enumerate(clear):
        for b in clear[:i]:
            x, y = a["start"], b["start"]
            if (
                x.get("age") is None
                or x["age"] != y.get("age")
                or x.get("trackTemp") != y.get("trackTemp")
            ):
                continue
            if x.get("fuel") is None or y.get("fuel") is None:
                continue
            kg = x["fuel"] - y["fuel"]
            if (
                "fuel" in channels(a)
                and "fuel" in channels(b)
                and abs(kg) >= max(a["fuelKg"], b["fuelKg"])
            ):
                effects.append((a["ms"] - b["ms"]) / kg)
    effect = median(effects) if len(effects) >= 3 and min(effects) > 0 else None
    temps = [max(r["tempMax"]) for r in selected if r.get("tempMax")]
    fuel = [r["start"]["fuel"] for r in selected if r["start"].get("fuel") is not None]
    sector_rows = [
        r["sectors"]
        for r in selected
        if len(r.get("sectors", ())) == 3 and all(r["sectors"])
    ]
    return selected, {
        "clearLaps": len(clear),
        "trafficLaps": len(rows) - len(clear),
        "fuelEffectMsKg": effect,
        "referenceKg": median(fuel) if fuel else None,
        "sectorMs": [median(col) for col in zip(*sector_rows)] if sector_rows else [],
        "peakSurfaceC": median(temps) if temps else None,
        "confidence": "limited" if len(clear) < 3 else "measured",
    }


def strategy_profiles(runs):
    profiles = {}
    for surface in range(3):
        buckets = defaultdict(list)
        slopes = defaultdict(list)
        for run in runs:
            previous = None
            for r in run["laps"]:
                a = r["start"]
                tyre = COMPOUNDS.get(a["compound"])
                if not channels(r) or not tyre or surface_for(a["weather"]) != surface:
                    previous = None
                    continue
                buckets[tyre].append(r)
                if (
                    previous
                    and previous["lap"] + 1 == r["lap"]
                    and previous["start"]["set"] == a["set"]
                    and previous["start"]["compound"] == a["compound"]
                ):
                    slopes[tyre].append((previous, r))
                previous = r
        tyres = {}
        for tyre, rows in buckets.items():
            selected, context = pace_sample([r for r in rows if "pace" in channels(r)])
            wear_rows = [r for r in rows if "wear" in channels(r)]
            trends = [
                b["ms"]
                - a["ms"]
                + (context["fuelEffectMsKg"] or 0) * (a["fuelKg"] or 0)
                for a, b in slopes[tyre]
                if a in selected
                and b in selected
                and (not context["fuelEffectMsKg"] or "fuel" in channels(a))
            ]
            tyres[tyre] = {
                **context,
                "paceMs": round(median(r["ms"] for r in selected))
                if selected
                else None,
                "paceLaps": len(selected),
                "laps": len(rows),
                "source": "Player",
                "trendMs": round(median(trends)) if trends else None,
                "pairs": len(trends),
                "trendSource": "Player",
                "medianAge": median(r["start"]["age"] or 0 for r in selected)
                if selected
                else 0,
                "wearPct": median(mean(r["deltaWear"]) for r in wear_rows)
                if wear_rows
                else None,
                "wheelRates": [
                    median(vals) for vals in zip(*(r["deltaWear"] for r in wear_rows))
                ],
                "wearLaps": len(wear_rows),
                "wearSource": "Player" if wear_rows else None,
            }
        counted = [r for rows in buckets.values() for r in rows]
        fuels = [r["fuelKg"] for r in counted if "fuel" in channels(r)]
        if counted:
            profiles[surface] = {
                "tyres": tyres,
                "basis": "Start Race Sim · player telemetry",
                "playerLaps": len(counted),
                "fuelLaps": len(fuels),
                "paceLaps": sum(s["paceLaps"] for s in tyres.values()),
                "wearLaps": sum(s["wearLaps"] for s in tyres.values()),
                "fieldLaps": 0,
                "kgPerLap": mean(fuels) if fuels else None,
                "fuelSd": pstdev(fuels) if fuels else None,
                "excludedLaps": sum(
                    bool(completed_lap(r))
                    and not channels(r)
                    and surface_for(r["start"]["weather"]) == surface
                    for run in runs
                    for r in run["laps"]
                ),
            }
    return profiles
