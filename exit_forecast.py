"""Independent pit-exit forecast. Input snapshots are never modified.

A non-stopper uses their on-track gap. A stopper uses time at the limiter
relative to our arrival, plus transit, work and non-overlapping holds. Once
we enter, freeze that reference frame instead of adding pit losses to gaps
that already include part of the visit.
"""

from collections import defaultdict
from dataclasses import dataclass
from math import isfinite
from statistics import median

import f125_core

# Compact order of columns in the per-driver audit for each saved projection.
# Queue is the additional hold if both teammates stop. The two probabilities
# are ppm. Movement is change versus normal travel excluding work and holds.
COLUMNS = (
    "slot",
    "order",
    "mate",
    "gap",
    "eta",
    "pit",
    "work",
    "before",
    "after",
    "penalty",
    "phase",
    "queue",
    "behind",
    "ifStopping",
    "movement",
)


def identity(car):
    return car.get("teamKey"), car.get("number"), car.get("name")


def team_pairs(cars):
    groups = defaultdict(list)
    for c in cars:
        team = c.get("teamKey")
        if team:
            groups[team].append(c["slot"])
    pairs = {}
    for drivers in groups.values():
        if len(drivers) == 2:
            a, b = drivers
            pairs[a], pairs[b] = b, a
    return pairs


def typical(values, default):
    return round(median(values)) if values else default


def recent_pace(car):
    """Only completed, clean laps. Do not extrapolate a pit or SC lap."""
    age = car.get("age")
    if not age or car.get("invalid") or car.get("tyreDataPublic") is False:
        return None
    last = car["lap"] - 1
    first = max(2, last - 2, last - age + 1)
    history = car.get("history") or ()
    laps = [
        history[n - 1][0]
        for n in range(first, min(last, len(history)) + 1)
        if n not in car.get("slowLaps", ())
        and history[n - 1][2] & 1
        and 30_000 <= history[n - 1][0] <= 600_000
    ]
    return round(median(laps)) if len(laps) >= 2 else None


def approach(raw, frame, me):
    length = raw.get("length")
    distance = me.get("distance")
    if not length or distance is None or not 0 <= distance <= length:
        return 0.0, None
    marker = frame.get("pitApproach") or {}
    known = marker.get("source") == "pit_flags" and marker.get("samples")
    line = marker.get("metres") if known else length
    if not line or not 0 < line <= length:
        line = length
    fraction = max(line - distance, 0.0) / length
    lap = recent_pace(me) or me.get("lastMs")
    if known and marker.get("etaMs") is not None and fraction < 0.1:
        eta = max(0, marker["etaMs"])
    elif lap and 30_000 <= lap <= 600_000:
        eta = round(fraction * lap)
    else:
        eta = None
    return fraction, eta


@dataclass(frozen=True)
class Reference:
    work: int
    before: int
    after: int
    wing: int
    count: int
    by_slot: dict

    @property
    def included(self):
        return self.work + self.before + self.after


def reference(raw, cars):
    profile = raw.get("laneProfile")
    if not profile:
        return None
    nominal, low, high, wing = profile
    if not 0 < low <= nominal <= high <= 120_000:
        return None
    work, before, after = [], [], []
    drivers = defaultdict(list)
    for c in cars:
        if not c.get("tyreDataPublic"):
            continue
        for value, holds in c.get("laneSamples", ()):
            if low <= value <= high:
                work.append(value)
                drivers[c["slot"]].append(value)
                if holds is not None:
                    before.append(holds[0])
                    after.append(holds[1])
    # Use only current-race completed services, never a later stop or a
    # single observed delay as the new normal. If a team's only sample is
    # missing we have no evidence that they work faster than the field.
    return Reference(
        typical(work, nominal),
        typical(before, 0),
        typical(after, 0),
        wing,
        len(work),
        {s: typical(v, nominal) for s, v in drivers.items()},
    )


@dataclass(frozen=True)
class Delays:
    # One verified visit per car. Preserve the pairing between service and
    # both holds, including the normal visits in the denominator.
    count: int
    excess: tuple[tuple[int, int], ...]


def delay_samples(raw, cars, ref):
    """One-sided stress relative to what the ordinary loss already paid for.

    The native receiver filters by race, class, wet/dry, safety phase and
    public tyre-only service. Missing stop clocks are not zeros. Four cars
    is the minimum for this empirical scenario set, not a reliability claim.
    """
    low, high = raw["laneProfile"][1:3]
    samples = {}
    routine = False
    for car in cars:
        if not car.get("tyreDataPublic") or car.get("result") != 2:
            continue
        for work, holds in reversed(car.get("laneSamples", ())):
            if holds is None or work < low:
                continue
            before, after = holds
            total = before + work + after
            if min(before, after) < 0 or total > 65535:
                continue
            # A faster operation can offset a longer release, and vice versa.
            # A shared-box queue can overlap only the pre-work component.
            extra = max(0, total - ref.included)
            pending = min(extra, max(0, before - ref.before))
            samples[car["slot"]] = (pending, extra - pending)
            routine |= work <= high
            break
    n = len(samples)
    return Delays(n, tuple(sorted(samples.values())) if n >= 4 and routine else ())


def delay_summary(rows, slot, loss, ref, evidence):
    probes, mixed = f125_core.exit_delay_risk(
        rows, slot, loss, ref.included, evidence.excess
    )

    def stats(values):
        rank, mean, one, two = values
        return [rank, round(mean, 6), one, two]

    # For compact audit storage each probe is [rank, mean places lost,
    # ppm losing >=1 / >=2]. Compare with a free box under the same choices.
    result = {"n": evidence.count, "probes": [stats(row) for row in probes]}
    if mixed is not None:
        outcome, band, mass = mixed
        result.update(
            estimate=stats(outcome),
            band=band,
            mass=[round(p, 9) for p in mass],
            excess=[d for d in evidence.excess if d != (0, 0)],
        )
    return result


def progress(car):
    if car.get("tyreDataPublic") is False:
        return None
    p = car.get("laneProgress")
    if p is None:
        return None
    elapsed, work, released, holds = p
    if not 0 <= work <= elapsed <= 65535 or (released and not work):
        return None
    if holds is not None and (min(holds) < 0 or sum(holds) + work > elapsed + 350):
        return None
    return elapsed, work, released, holds


def visit(row, reading):
    """Replace elapsed work, never add it on top of forecast work."""
    elapsed, work, released, holds = reading
    row["pit"] = 100
    row["phase"] = 3 if released else 2 if work else 1
    row["work"] = work if released else max(row["work"], work)
    if holds is not None:
        before, after = holds
        # A served time penalty may also appear in the pre-service stationary
        # interval. Charge only the unobserved remainder of that penalty.
        # A rival may already be waiting at the approach tick. Both readings
        # are cumulative, so always deduct from the original total.
        total = row.setdefault("penaltyTotal", row["penalty"])
        row["penalty"] = max(0, total - before)
        row["before"] = before if work else max(before, row["before"])
        row["after"] = max(after, row["after"])
    return elapsed


@dataclass(frozen=True)
class Route:
    """One frozen green-flag approach from prior visits on this branch.

    Distances are unwrapped relative to the start line at the end of our
    in-lap. The Rust curve gives milliseconds back from the observed exit
    marker for each preceding 20 m. It never contains a predicted position.
    """

    lap: int
    length: int
    entry: float
    exit: float
    moving: int
    coast: float
    launch: int
    count: int
    road: tuple

    def offset(self, car):
        distance = car.get("distance")
        if distance is None or not 0 <= distance <= self.length + 1:
            return None
        return (car["lap"] - self.lap - 1) * self.length + distance

    def remaining(self, at):
        if at is None:
            return None
        if at >= self.exit:
            return 0
        i, part = divmod(self.exit - at, 20)
        index = int(i)
        if index + 1 >= len(self.road):
            return None
        left, right = self.road[index : index + 2]
        return round(left + (right - left) * part / 20)

    @property
    def road_ms(self):
        return self.remaining(self.entry)

    def road_gap(self, item, car, elapsed):
        if car.get("pit") or item["phase"]:
            return
        travel = self.remaining(self.offset(car))
        if travel == 0:
            # This car has already crossed the merge point on the road.
            item["gap"] = min(-1, item["gap"])
            return
        if travel is not None:
            # Signed time on the road at the same marker as the pit exit.
            # elapsed < 0 on approach, then our observed in-lane clock.
            item["gap"] = elapsed + travel - self.road_ms

    def moving_delta(self, car, reading):
        elapsed, work, released, holds = reading
        at = self.offset(car)
        if not work or holds is None or at is None or not self.entry <= at <= self.exit:
            return 0
        # Estimate the remaining acceleration deficit at the box. With
        # constant acceleration, lost coasting time is quadratic in the
        # remaining speed difference. Coasting and stopped time never overlap.
        speed = car.get("speed") or 0
        fraction = min(1, max(0, speed / (3.6 * self.coast))) if released else 0
        launch = self.launch * (1 - fraction) ** 2
        moving_now = elapsed - work - sum(holds)
        if moving_now < 0:
            return 0
        total = moving_now + 1000 * (self.exit - at) / self.coast + launch
        return round(total - self.moving) if 0 <= total <= 65000 else 0

    def evidence(self):
        return {
            "entryM": round(self.entry, 2),
            "exitM": round(self.exit, 2),
            "movingMs": self.moving,
            "coastMps": round(self.coast, 2),
            "launchMs": self.launch,
            "visits": self.count,
            "roadMs": self.road_ms,
            "spanM": (len(self.road) - 1) * 20,
        }


def route_for(raw, me):
    data = raw.get("laneRoute")
    if not data or raw.get("safety") or raw.get("yellow") or not raw.get("length"):
        return None
    r = Route(me["lap"], raw["length"], *data)
    at = r.offset(me)
    if (
        r.count < 2
        or at is None
        or not -20 <= r.entry - at <= r.length / 6
        or not 5 <= r.coast <= 45
        or not r.road_ms
        or r.road_ms >= r.moving
        or r.remaining(at) is None
    ):
        return None
    return r


def estimate(raw, frame, quote, odds):
    """Only the same timing tick as the existing pre-entry forecast."""
    clock = raw.get("laneClockMs")
    if clock is None or not isfinite(clock) or clock < 0:
        return None
    slot = quote["slot"]
    active = [c for c in raw["cars"] if c.get("result") == 2 and c.get("position")]
    me = next((c for c in active if c["slot"] == slot), None)
    if not me or progress(me) or len(active) > 24:
        return None
    ref = reference(raw, active)
    if not ref or not 0 < ref.included <= quote["lossMs"]:
        return None
    clocks = dict(raw.get("forecastGaps") or ())

    def gap(c):
        return clocks.get(c["position"], c.get("raceGapMs"))

    mine = gap(me)
    if mine is None or len({c["position"] for c in active}) != len(active):
        return None
    fraction, to_entry = approach(raw, frame, me)
    route = route_for(raw, me)
    if route:
        to_entry = max(0, route.remaining(route.offset(me)) - route.road_ms)
    pace = recent_pace(me) if not quote["safety"] and fraction else None
    pairs = team_pairs(active)
    rows = []
    for c in active:
        s = c["slot"]
        their_gap = gap(c)
        if their_gap is None or abs(their_gap - mine) > 3_600_000:
            return None
        delta = their_gap - mine
        same = c["lap"] == quote["lap"]
        price = odds.get(s, 0) if same else 0
        eta = delta
        if pace and same and s != slot:
            other = recent_pace(c)
            if other is not None:
                # A large pace discrepancy is not evidence of free air.
                # Bound drift by the remaining fraction of the observed gap.
                drift = round((other - pace) * fraction)
                eta += max(-abs(delta), min(abs(delta), drift))
        # A reported in-lap is a commitment signal in the existing model.
        # A real lane clock supersedes it. Never charge a second stop to
        # a car that has gone out already.
        lane = progress(c)
        if s == slot or (same and c.get("driverStatus") == 2 and not c.get("pit")):
            price = 100
        if c.get("pit") and not lane and s != slot:
            # Without a valid timer we can only carry forward the part of the
            # ordinary loss not yet included in this same-frame gap.
            accrued = c.get("accruedPitLossMs")
            if accrued is not None:
                eta -= min(max(accrued, 0), quote["lossMs"])
                price = 100
            else:
                price = 0
        race_eta = None
        if s != slot and lane:
            if to_entry is None:
                return None
            eta = -lane[0] - to_entry
            # Local arrival is for the shared box. If their stop belongs
            # to another scoring lap, that timestamp is NOT a race gap.
            entry_lap, entry_gap = c.get("laneOrigin") or (c.get("pitEntryLap"), None)
            if entry_lap and entry_lap != quote["lap"]:
                race_eta = entry_gap
                if race_eta is None and not quote.get("gapRecovery"):
                    paid = c.get("accruedPitLossMs")
                    if paid is not None and 0 <= paid <= lane[0] + 350:
                        race_eta = delta - paid
                if race_eta is None or abs(race_eta) > 3_600_000:
                    return None
        if abs(eta) > 3_600_000:
            return None
        # A completely broken front wing is the only pre-entry repair
        # assumption. Other damage does not disclose the driver's choice.
        wing = ref.wing if c.get("tyreDataPublic") and c.get("wingDamage") == 100 else 0
        penalty = (
            c.get("penalties", (0, 0, 0))[0] * 1000 if c.get("servePenalty") else 0
        )
        row = {
            "slot": s,
            "order": c["position"],
            "mate": pairs.get(s),
            "gap": delta,
            "eta": eta,
            "race_eta": race_eta,
            "pit": price,
            "work": ref.by_slot.get(s, ref.work) + wing,
            "before": ref.before,
            "after": ref.after,
            "penalty": penalty,
            "phase": 0,
            "movement": 0,
        }
        if lane:
            visit(row, lane)
            if route:
                row["movement"] = route.moving_delta(c, lane)
        elif route and s != slot:
            route.road_gap(row, c, -to_entry)
        rows.append(row)
    return Anchor(
        quote["t"],
        quote["tick"],
        clock,
        quote["epoch"],
        quote["lap"],
        slot,
        quote["lossMs"],
        quote["mask"],
        quote["safety"],
        ref,
        rows,
        {c["slot"]: identity(c) for c in active},
        route,
    )


def strategy_delays(raw, active, me):
    """Price elective stops on a review tick, independent of the DB observer."""
    if (
        raw.get("paused")
        or raw.get("handoff")
        or raw.get("spectating")
        or raw.get("sessionType") not in (15, 16, 17, 19, 20)
        or raw.get("safety") not in (0, 1, 2)
        or me.get("pit")
        or me.get("servePenalty")
        or me.get("wingDamage") == 100
    ):
        return None
    ref = reference(raw, active)
    if not ref:
        return None
    samples = delay_samples(raw, active, ref).excess
    # The predictive probability of an uncommitted teammate stays in the
    # diagnostic distribution. Only a live pit signal can price a shared box.
    queue = 0
    mate = team_pairs(active).get(me["slot"])
    if mate is not None and any(
        c["slot"] == mate and (progress(c) or c.get("driverStatus") == 2)
        for c in active
    ):
        queue = confirmed_queue(raw, me)
    if queue or any(a or b for a, b in samples):
        return queue, samples
    return None


def confirmed_queue(raw, me):
    exposure = raw.get("rejoinExposure")
    if not exposure:
        return 0
    tick, slot, lap, safety, loss, mask = exposure
    if (
        tick != raw.get("timingFrame")
        or slot != me["slot"]
        or lap != me["lap"]
        or safety != raw.get("safety")
    ):
        return 0
    quote = {
        "t": 0,
        "tick": tick,
        "slot": slot,
        "lap": lap,
        "safety": safety,
        "lossMs": loss,
        "epoch": raw["epoch"],
        "mask": mask,
    }
    anchor = estimate(raw, {}, quote, {})
    if not anchor:
        return 0
    own = next(c for c in anchor.cars if c["slot"] == slot)
    if not any(
        c["slot"] == own["mate"] and c["pit"] == 100 and c["phase"] < 3
        for c in anchor.cars
    ):
        return 0
    checks = f125_core.exit_projection(anchor.cars, slot, loss, anchor.ref.included)[4]
    return next((q for s, q, _, _ in checks if s == slot and 0 < q <= 65535), 0)


@dataclass
class Anchor:
    t: int
    tick: int
    clock: int
    epoch: int
    lap: int
    slot: int
    loss: int
    mask: int
    safety: int
    ref: Reference
    cars: list
    identities: dict
    route: Route | None
    recovered: bool = False

    def pre_entry(self, raw):
        price = self.project(self.cars, self.clock)
        evidence = delay_samples(raw, raw["cars"], self.ref)
        price["delayRisk"] = delay_summary(
            self.cars, self.slot, price["netMs"], self.ref, evidence
        )
        return price

    def project(self, rows, clock, elapsed=0):
        loss = (
            self.route.moving - self.route.road_ms + self.ref.included
            if self.route
            else self.loss
        )
        rank, average, band, mass, checks, stress = f125_core.exit_projection(
            rows, self.slot, loss, self.ref.included
        )
        # Persist only cars that can affect order or are under a timing
        # comparison. The distribution always includes the entire field.
        detail = []
        for car, (slot, queue, behind, conditional) in zip(rows, checks, strict=True):
            if (
                slot == self.slot
                or self.mask & (1 << slot)
                or car["pit"]
                or car["phase"]
                or car["mate"] == self.slot
                or queue
            ):
                detail.append(
                    [
                        *(car[k] for k in COLUMNS[:11]),
                        queue,
                        behind,
                        conditional,
                        car["movement"],
                    ]
                )
        return {
            "anchor": self.tick,
            "start": self.t,
            "clock": clock,
            "elapsed": elapsed,
            "rank": rank,
            "mean": round(average, 6),
            "band": band,
            "mass": [round(p, 9) for p in mass],
            "extraSecond": stress,
            "netMs": loss,
            "route": self.route.evidence() if self.route else None,
            "normal": [self.ref.work, self.ref.before, self.ref.after, self.ref.count],
            "cars": detail,
            "otherLap": [
                (c["slot"], c["race_eta"]) for c in rows if c["race_eta"] is not None
            ],
        }


def recover(raw, frame, t):
    """Supplement only. This never supplies missing gaps to the race planner.

    Re-establish the relative clock by an observed crossing, a live lane
    timer or two independent references. Without an intact entry forecast
    only observed pit commitments are counted. The other cars stay on track
    in this scenario, which is labelled and scored separately.
    """
    tick, slot, lap, safety, loss = raw["unpricedApproach"]
    if (
        tick != raw["timingFrame"]
        or frame.get("strategyTick") != tick
        or frame.get("session") != f"{raw['uid']}/{raw['epoch']}"
        or frame.get("mode") != "race"
        or frame.get("lap") != lap
        or raw.get("rejoinExposure")
        or raw.get("boxNowPosition") is not None
        or slot != raw["player"]
        or safety != raw.get("safety")
        or not 0 < lap < raw["totalLaps"]
        or not 0 < loss <= 120000
    ):
        return None
    field = [c for c in raw["cars"] if c.get("result") == 2]
    me = next((c for c in field if c["slot"] == slot), None)
    if (
        not me
        or me.get("pit")
        or me.get("lap") != lap
        or any(not c.get("position") for c in field)
    ):
        return None
    crossed = dict(raw.get("passageGaps") or ())
    leader = next((c["slot"] for c in field if c["position"] == 1), None)
    mine = me.get("raceGapMs")
    if mine is None and leader in crossed and crossed[leader] < 0:
        mine = -crossed[leader]
    if mine is None:
        anchors = [
            c["raceGapMs"] - crossed[c["slot"]]
            for c in field
            if c["slot"] in crossed
            and c.get("raceGapMs") is not None
            and not c.get("pit")
            and c.get("driverStatus") in (1, 4)
        ]
        if len(anchors) >= 2:
            mine = round(median(anchors))
    gaps = []
    signals = {"lane": [], "passage": [], "clock": []}
    mask = 0
    for c in field:
        s = c["slot"]
        if s == slot:
            delta = 0
        elif current := progress(c):
            # The arrival clock is replaced by -elapsed - time_to_entry in
            # estimate(). This car does not need an on-track timing split.
            delta = -current[0]
            signals["lane"].append(s)
        elif c.get("pit"):
            return None
        elif s in crossed:
            delta = crossed[s]
            signals["passage"].append(s)
        elif mine is not None and mine >= 0 and c.get("raceGapMs") is not None:
            delta = c["raceGapMs"] - mine
            signals["clock"].append(s)
        else:
            return None
        if s != slot:
            mask |= 1 << s
        gaps.append((c["position"], delta))
    if not signals["lane"] and not signals["passage"]:
        return None
    quote = {
        "t": t,
        "tick": tick,
        "epoch": raw["epoch"],
        "lap": lap,
        "slot": slot,
        "safety": safety,
        "lossMs": loss,
        "mask": mask,
        "gapRecovery": signals,
    }
    anchor = estimate(dict(raw, forecastGaps=gaps), frame, quote, {})
    if not anchor:
        return None
    anchor.recovered = True
    quote["exitOrder"] = anchor.pre_entry(raw)
    return anchor, quote


def context(raw, origin):
    weather = raw.get("weather")
    return (
        origin,
        raw.get("recordingId"),
        raw.get("uid"),
        raw.get("epoch"),
        raw.get("player"),
        raw.get("format"),
        raw.get("sessionType"),
        raw.get("track"),
        raw.get("safety"),
        weather >= 3 if weather in range(6) else None,
    )


class Timer:
    """In-lane updates use only the preceding, same-branch approach."""

    def __init__(self):
        self.key = None
        self.anchor = None
        self.lanes = {}
        self.retired = set()
        self.entered = False
        self.last = None

    def clear(self):
        self.anchor = None
        self.lanes.clear()
        self.retired.clear()
        self.entered = False
        self.last = None

    def update(self, raw, frame, origin, t, quote, odds):
        key = context(raw, origin)
        if key != self.key:
            self.clear()
            self.key = key
        clock = raw.get("laneClockMs")
        tick = raw.get("timingFrame")
        if (
            clock is None
            or not isfinite(clock)
            or clock < 0
            or tick is None
            or t is None
            or raw.get("handoff")
            or raw.get("spectating")
            or raw.get("sessionType") not in (15, 16, 17, 19, 20)
            or raw.get("safety") not in (0, 1, 2)
            or frame.get("raceFinished")
        ):
            self.clear()
            return None
        if raw.get("paused") or frame.get("paused"):
            return None
        if self.last:
            last_tick, last_clock = self.last
            if last_tick == tick:
                return None
            if tick < last_tick or not 0 <= clock - last_clock <= 2000:
                self.clear()
        self.last = tick, clock
        if quote is not None:
            self.lanes.clear()
            self.retired.clear()
            self.entered = False
            self.anchor = estimate(raw, frame, quote, odds)
            if self.anchor:
                quote["exitOrder"] = self.anchor.pre_entry(raw)
            return None
        a = self.anchor
        if (
            raw.get("unpricedApproach")
            and not self.entered
            and (a is None or a.recovered or max(t - a.t, clock - a.clock) > 2000)
        ) and (candidate := recover(raw, frame, t)):
            self.lanes.clear()
            self.retired.clear()
            self.anchor, price = candidate
            return price
        if a is None:
            return None
        field = {c["slot"]: c for c in raw.get("cars", ())}
        me = field.get(a.slot)
        if not me or me.get("result") != 2:
            self.clear()
            return None
        here = progress(me)
        if not here:
            if self.entered or clock - a.clock > 2000:
                self.clear()
            return None
        elapsed = here[0]
        # Use game milliseconds for duration. Wall time may include a pause.
        if (
            not -35
            <= clock - a.clock - elapsed
            <= 2000  # two 60 Hz ticks of clock skew
            or t <= a.t
            or tick <= a.tick
            or not 0 <= me["lap"] - a.lap <= 1
        ):
            self.clear()
            return None
        self.entered = True
        rows = []
        for old in a.cars:
            s = old["slot"]
            c = field.get(s)
            if s in self.retired and not c:
                # The game can remove a retired car from the next packet.
                continue
            if not c or identity(c) != a.identities[s]:
                self.clear()
                return None
            if c.get("result") in (4, 5, 6, 7):
                # A retirement is observed independently of the player's rank.
                self.retired.add(s)
                continue
            if c.get("result") != 2 or s in self.retired:
                self.clear()
                return None
            item = dict(old)
            current = progress(c)
            if current is not None:
                their_time = visit(item, current)
                item["eta"] = elapsed - their_time
                entry_lap, _ = c.get("laneOrigin") or (c.get("pitEntryLap"), None)
                if (
                    s != a.slot
                    and entry_lap
                    and entry_lap != a.lap
                    and not old["phase"]
                ):
                    # The other car entered after us. Use the gap already
                    # frozen before our stop, never a new mid-pit race rank.
                    item["race_eta"] = old["gap"]
                if a.route:
                    item["movement"] = a.route.moving_delta(c, current)
                self.lanes[s] = item
            elif s in self.lanes or old["phase"]:
                # Keep the already observed discharge only after a verified
                # release. A reset timer or missing packet is not an exit.
                last = self.lanes.get(s, old)
                if last["phase"] != 4 and (
                    last["phase"] != 3
                    or c.get("pit")
                    or c.get("driverStatus") not in (3, 4)
                ):
                    self.clear()
                    return None
                item = dict(last, phase=4, pit=100)
                self.lanes[s] = item
            elif c["lap"] > a.lap:
                item["pit"] = 0
            elif c.get("driverStatus") == 2 and c["lap"] == a.lap:
                item["pit"] = 100
            # A local yellow suspends green road projection, not the directly
            # observed lane timers. A changed SC/VSC state resets the anchor.
            if a.route and s != a.slot and not raw.get("yellow"):
                a.route.road_gap(item, c, elapsed)
            rows.append(item)
        if len(rows) != len(a.cars):
            active = {item["slot"] for item in rows}
            for item in rows:
                if item["mate"] not in active:
                    item["mate"] = None
        return {
            "t": t,
            "tick": tick,
            "epoch": a.epoch,
            "lap": a.lap,
            "slot": a.slot,
            "safety": a.safety,
            "lossMs": a.loss,
            "exitOrder": a.project(rows, clock, elapsed),
        }
