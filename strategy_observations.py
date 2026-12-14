"""Strategy-only evidence from the current race. No session state or disk access."""

from statistics import median


def battle_cost(raw, active, lap, prior, excluded):
    """Time spent passing or following, matched to this car's own clear lap."""
    if raw.get("safety") or raw.get("weather", 0) >= 3:
        return prior, {}
    duels = raw.get("cleanBattles") or ()
    if not duels:
        return prior, {}
    field = {c["slot"]: c for c in active}
    involved = {(slot, n) for n, a, b, _ in duels for slot in (a, b)}
    clear = set(raw.get("clearRaceLaps", ()))
    passes = held = 0
    matched = {}
    for n, slot, front, passed in duels:
        car = field.get(slot)
        if not car or front not in field or not 2 <= n < lap:
            continue
        if n in excluded[slot] or n in excluded[front]:
            continue
        passes += int(passed)
        held += int(not passed)
        history = car.get("history", ())

        def clean(i, car=car, history=history, slot=slot):
            if (
                i < 2
                or i >= min(lap, car["lap"])
                or i > len(history)
                or i in excluded[slot]
            ):
                return None
            ms, _, bits = history[i - 1]
            return ms if bits & 1 and 30000 <= ms <= 600000 else None

        time = clean(n)
        if time is None:
            continue
        # Only adjacent laps: cannot cross a pit entry, change of set or caution.
        neighbours = [
            ms
            for i in (n - 1, n + 1)
            if (slot, i) in clear and (slot, i) not in involved and (ms := clean(i))
        ]
        if neighbours:
            matched.setdefault(slot, []).append(time - median(neighbours))
    # One vote per driver. Don't let two cars trading positions set the
    # passing budget of the whole field. Three prior votes as in traffic_cost.
    count = len(matched)
    stats = {"passes": passes, "held": held, "matchedDrivers": count, "priorMs": prior}
    if count < 3:
        return prior, stats
    delay = median(median(times) for times in matched.values())
    # Keep the forecast's existing three-second rejoin horizon as the bound.
    observed = min(3000, max(0, round(delay)))
    stats["observedDelayMs"] = observed
    base = 1000 if prior is None else prior
    return max(1, round((3 * base + count * observed) / (3 + count))), stats


def atypical_laps(raw, me, excluded):
    """Quarantine a driver-specific outlier only if laps and sensors agree.

    Each sensor row is (lap, initial and final inner C, deployed minus recovered J,
    mean maximum absolute wheel slip ratio, fraction of overtake frames).
    """
    rows = raw.get("driverLapSensors") or ()
    if len(rows) < 4 or raw.get("safety"):
        return {}
    start = max((n + 2 for n, _ in me.get("stints", ()) if n < 255), default=2)
    history = me.get("history", ())
    data = {}
    for n, initial, final, energy, slip, boost in rows:
        if start <= n < me["lap"] and n not in excluded and n <= len(history):
            ms, _, bits = history[n - 1]
            if bits & 1 and 30000 <= ms <= 600000:
                data[n] = (ms, initial, final, energy, slip, boost)
    if len(data) < 4:
        return {}

    def unusual(value, values, floor):
        group = [v for v in values if v is not None]
        if value is None or len(group) < 3:
            return 0
        center = median(group)
        spread = median(abs(v - center) for v in group)
        delta = value - center
        return delta if abs(delta) > max(3 * spread, floor) else 0

    reasons = {}
    for n, (ms, initial, final, energy, slip, boost) in data.items():
        peers = [row for i, row in data.items() if i != n]

        def deviation(value, column, floor, peers=peers):
            return unusual(value, (row[column] for row in peers), floor)

        pace = deviation(ms, 0, 1000)
        if not pace:
            continue
        if pace > 0 and deviation(slip, 4, 0.01) > 0:
            reasons[n] = "slip"
        elif (
            pace > 0
            and initial is not None
            and final is not None
            and final > initial
            and deviation(initial, 1, 5) < 0
        ):
            reasons[n] = "coldTyres"
        elif (
            pace < 0
            and deviation(energy, 3, 500_000) > 0
            and (boost is None or deviation(boost, 5, 0.1) > 0)
        ):
            reasons[n] = "deployment"
    # Preserve sustained changes. Never throw out a run of laps as an isolated event.
    return {
        n: why
        for n, why in reasons.items()
        if n - 1 not in reasons and n + 1 not in reasons
    }
