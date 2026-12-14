"""Project the app's chosen stints from observed wear and clean lap times."""

from functools import lru_cache
from itertools import pairwise
from statistics import median

import f125_core
from fuel_strategy import fuel_estimate
from live_timing import (
    COMPOUNDS,
    current_tyre,
    ddu_strategy_phase,
    minimum_sets,
    pit_laps,
    race_kind,
    set_life,
    surface_for,
    two_dry_required,
    weather_laps,
)
from practice_strategy import schedules
from strategy_observations import atypical_laps
from strategy_restart import with_history

RACES = (15, 16, 17, 19, 20)
reference = lru_cache(maxsize=15)(f125_core.tyre_model)


def race_context(raw):
    """A session packet often arrives before the full timing frame on the grid."""
    identity = raw.get("sessionIdentity")
    if raw.get("sessionType") or not identity or identity[4] not in RACES:
        return raw
    return {
        **raw,
        "seasonLink": identity[1],
        "weekendLink": identity[2],
        "track": identity[3],
        "sessionType": identity[4],
        "totalLaps": raw.get("gridRaceDistance"),
        "weather": raw.get("gridWeather"),
    }


def rates_for(surface, samples, live):
    """Anchor missing compound rates to measured pace and the Rust model's relative life."""
    rows = {t: dict(s) for t, s in samples.items()}
    if live:
        tyre, values = live
        rows[tyre] = {**rows.get(tyre, {}), **values}
    bases, lives = [], []
    for t, row in rows.items():
        nominal, slope, offset = reference(t, surface)
        if row.get("paceMs"):
            bases.append(row["paceMs"] - offset - row.get("medianAge", 0) * slope)
        if (row.get("wearPct") or 0) > 0:
            lives.append(nominal * row["wearPct"])
    rates = {}
    for t in COMPOUNDS.values():
        nominal, prior, offset = reference(t, surface)
        row = rows.get(t, {})
        rate = row.get("wearPct") or (median(lives) if lives else 75) / nominal
        pairs = row.get("pairs", 0)
        trend = row.get("trendMs")
        slope = (
            prior
            if trend is None
            else round(max(25, min(350, (3 * prior + pairs * trend) / (3 + pairs))))
        )
        pace = (
            row["paceMs"] - row.get("medianAge", 0) * slope
            if row.get("paceMs")
            else median(bases) + offset
            if bases
            else None
        )
        rates[t] = rate, round(pace) if pace else None, slope
    return rates


def recent_measurements(raw, car, tyre, age):
    if not tyre or age is None:
        return None
    result = {}
    wear = car.get("completedWear") or []
    if len(wear) >= 3:
        typical = median(sum(row) / 4 for row in wear)
        if typical > 0:
            result["wearPct"] = typical
    lap = car["lap"]
    excluded = pit_laps(raw, car) | set(car.get("slowLaps", ()))
    if car["slot"] == raw["player"]:
        excluded.update(atypical_laps(raw, car, excluded))
    clean = [
        (i, ms)
        for i, (ms, _, valid) in enumerate(car.get("history", ()), 1)
        if max(2, lap - age, lap - 5) <= i < lap
        and i not in excluded
        and valid & 1
        and 30000 <= ms <= 600000
    ]
    if clean:
        slopes = [b - a for (i, a), (j, b) in pairwise(clean) if j == i + 1]
        result.update(
            paceMs=median(ms for _, ms in clean),
            medianAge=median(age - lap + i for i, _ in clean),
        )
        if slopes:
            result.update(trendMs=median(slopes), pairs=len(slopes))
    return (tyre, result) if result else None


def projected_point(x, worn, age, metric):
    _, base, slope = metric
    return [
        round(x, 3),
        round(max(0, 100 - worn), 1),
        round(base + age * slope) if base is not None else None,
    ]


def restart_chart(raw, frame, profiles, pit_ms):
    """Price the remaining distance without charging a free restart tyre swap."""
    car = next((c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), {})
    offset = max(0, car.get("lap", 1) - 1)
    remaining = raw["totalLaps"] - offset
    if remaining < 2 or not car.get("tyreSets") or not car.get("stints"):
        return project(raw, frame, profiles, pit_ms)
    choices = []
    choices_of_set = {
        (COMPOUNDS[s[0]], bool(s[5]))
        for s in car["tyreSets"]
        if s[0] in COMPOUNDS and (s[2] or s[5]) and s[1] < 100
    }
    for t, keep in sorted(choices_of_set):
        # Remove only the physical take-off. A different set of the same
        # compound is also a possible restart tyre. No time or fuel is added.
        allocation = [s for s in car["tyreSets"] if keep or not s[5]]
        context = {
            **raw,
            "totalLaps": remaining,
            "events": [],
            "safety": 0,
            "gridStart": t,
            "raceKind": race_kind(raw),
            "requiredTyres": frame.get("requiredTyres", ()),
            "previousSets": len(car["stints"]) - int(keep),
            "usedBefore": [COMPOUNDS[c] for _, c in car["stints"] if c in COMPOUNDS],
            "originalDistance": raw["totalLaps"],
            "cars": [
                {
                    **car,
                    "tyreSets": allocation,
                    "lap": 0,
                    "flag": 0,
                    "currentMs": 0,
                    "result": 2,
                }
            ],
        }
        chart = project(context, None, profiles, pit_ms)
        if not chart or not chart["segments"]:
            continue
        for seg in chart["segments"]:
            seg["start"] += offset
            seg["end"] += offset
            for point in seg["points"]:
                point[0] += offset
        chart.update(
            total=raw["totalLaps"],
            onGrid=False,
            planSource="Restart estimate",
            projectionBasis=projection_basis(raw, car["tyreSets"], "Restart"),
            restartChange=not keep,
        )
        choices.append(chart)

    def restart_order(chart):
        # With no FP pace two legal no-stop swaps can tie. The iteration
        # order of a Python set must never decide the restart compound.
        first = chart["segments"][0]
        limit = first.get("limitLaps")
        spare = limit - (first["end"] - first["start"]) if limit is not None else -1
        return (
            chart["durationMs"] or float("inf"),
            len(chart["segments"]),
            chart.get("restartChange", False),
            -spare,
            first["tyre"],
        )

    return min(choices, key=restart_order, default=None) or project(
        raw, frame, profiles, pit_ms
    )


def fits(chart, car):
    parts = chart["segments"]
    inventory = list(car["tyreSets"])
    for i, part in enumerate(parts):
        if (
            part.get("limitLaps") is not None
            and part["limitLaps"] < part["end"] - part["start"]
        ):
            return False
        candidates = [
            s
            for s in inventory
            if COMPOUNDS.get(s[0]) == part["tyre"]
            and (s[5] if i == 0 else s[2] and not s[5])
            and s[1] < 100
            and s[3] is not None
            and s[3] >= part["end"] - part["start"]
        ]
        if not candidates:
            return False
        inventory.remove(min(candidates, key=lambda s: s[1]))
    return bool(parts)


def retained_chart(raw, profiles, pit_ms, prior):
    if (
        not prior
        or prior["total"] != raw["totalLaps"]
        or raw.get("weather") not in range(6)
    ):
        return None
    car = next((c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), {})
    tyre = current_tyre(car)[0]
    if (
        not car.get("tyreSets")
        or not tyre
        or prior["start"] != tyre
        or prior["surface"] != surface_for(raw["weather"])
        or any(
            surface_for(w) != prior["surface"] and (w < 3 or chance >= 50)
            for _, w, chance in raw.get("weatherOutlook", ())
        )
    ):
        return None
    parts = [(0, tyre)] + [(s["lap"], s["tyre"]) for s in prior["stops"]]
    segments = tuple(
        (t, end - at)
        for (at, t), end in zip(parts, [x[0] for x in parts[1:]] + [raw["totalLaps"]])
    )
    if any(n <= 0 for _, n in segments):
        return None
    chart = project(raw, None, profiles, pit_ms, game_stints=segments)
    if chart and fits(chart, car):
        return chart


def planned_grid(raw, profiles, pit_ms, menu=None, *, prior=None):
    """Use menu evidence for constraints, never require matching game pit laps."""
    kind = race_kind(raw)
    if menu and (
        menu.laps != raw.get("totalLaps") or (kind and menu.kind and kind != menu.kind)
    ):
        return grid_projection(raw, profiles, pit_ms, menu)
    if menu and menu.ambiguous:
        chart = project(raw, None, profiles, pit_ms, game_stints=())
        if chart is not None:
            chart["gridMessage"] = "Confirm the mandatory tyre rule in the game"
        return chart
    inventory = next(
        (
            c.get("tyreSets")
            for c in raw.get("cars", ())
            if c["slot"] == raw.get("player")
        ),
        None,
    )
    if not inventory and not raw.get("gridTyreSets"):
        chart = project(raw, None, profiles, pit_ms, game_stints=())
        if chart is not None:
            chart["gridMessage"] = "Waiting for tyre set inventory from the game"
        return chart
    rules = menu.required if menu and menu.required else raw.get("requiredTyres", ())
    context = {
        **raw,
        "requiredTyres": rules,
        "menuRule": bool(menu and menu.required),
        "raceKind": kind or (menu.kind if menu else None),
    }
    chart = retained_chart(context, profiles, pit_ms, prior)
    if chart:
        chart.update(required=rules, planSource="Weekend plan", retained=True)
        return chart
    chart = project(context, None, profiles, pit_ms)
    if chart:
        chart.update(required=rules, planSource="App projection")
    return chart


def grid_projection(raw, profiles, pit_ms, menu):
    """Rank complete game offers only after reconciling this race's physical sets."""

    def waiting(message):
        chart = project(raw, None, profiles, pit_ms, game_stints=())
        if chart is not None:
            chart["gridMessage"] = message
        return chart

    if not menu or menu.laps != raw.get("totalLaps"):
        return waiting("Open the in-game Race Strategy screen")
    kind = race_kind(raw)
    if menu.kind and kind and menu.kind != kind:
        return waiting("Waiting for the current race strategy")
    if not kind and menu.kind:
        raw = {**raw, "raceKind": menu.kind}
    if not menu.offers:
        return waiting("Waiting for a readable in-game strategy")
    car = next((c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), {})
    if not (car.get("tyreSets") or raw.get("gridTyreSets")):
        return waiting("Waiting for tyre set inventory from the game")
    candidates = []
    for offer in menu.offers:
        compounds = {t for t, _ in offer}
        if (
            not offer
            or sum(n for _, n in offer) != menu.laps
            or any(n <= 0 or t not in COMPOUNDS.values() for t, n in offer)
            or not all(compounds.intersection(group) for group in menu.required)
        ):
            continue
        chart = project(raw, None, profiles, pit_ms, game_stints=offer)
        if chart:
            candidates.append(chart)
    if not candidates:
        return waiting("No game strategy matches the available tyres and race rules")
    return min(
        candidates,
        key=lambda c: c["durationMs"] if c["durationMs"] is not None else float("inf"),
    )


def projection_basis(raw, sets, distance="Race distance"):
    groups = [" or ".join(g) for g in raw.get("requiredTyres") or () if g]
    rule = (
        ("Menu · " if raw.get("menuRule") else "Weekend · ") + " + ".join(groups)
        if groups
        else "Rules assumed"
    )
    inventory = (
        "Projected sets"
        if raw.get("weekendPreview")
        else "Race sets"
        if sets
        else "Sets pending"
    )
    return {"distance": distance, "sets": inventory, "rules": rule}


def project(raw, frame, profiles, pit_ms, *, game_stints=None):
    total = raw.get("totalLaps")
    if (
        raw.get("sessionType") not in RACES
        or not total
        or not 1 < total <= 100
        or raw.get("weather") not in range(6)
        or raw.get("spectating")
        or (frame or {}).get("raceFinished")
    ):
        return None
    phase = ddu_strategy_phase(raw)
    # A carried-over last lap time can put the timing frame in race mode before lights out.
    if phase == "grid" and frame and frame["mode"] != "grid":
        frame = None
    suspended = phase == "red"
    grid = not suspended and (frame is None or frame["mode"] == "grid")
    car = next((c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), {})
    red_changes = (frame or {}).get("restartServices", ())
    if car and red_changes and not grid:
        car = with_history(car, red_changes)
    if not grid and (not car or car.get("result") != 2):
        return None
    if grid and not car.get("tyreSets") and raw.get("gridTyreSets"):
        car = {**car, "tyreSets": raw["gridTyreSets"]}
    tyre, age = current_tyre(car)
    surface = surface_for(raw["weather"])
    live = recent_measurements(raw, car, tyre, age) if not grid else None
    rates = [
        rates_for(
            s, profiles.get(s, {}).get("tyres", {}), live if s == surface else None
        )
        for s in range(3)
    ]
    lap = 1 if grid else max(1, car["lap"])
    if lap > total:
        return None
    source_sets = car.get("tyreSets") or ()
    sets = [
        (COMPOUNDS[t], worn, fitted, life)
        for t, worn, available, life, _, fitted in source_sets
        if t in COMPOUNDS and (available or fitted)
    ]
    # A provisional pre-grid plan assumes one fresh set per compound while inventory is pending.
    if not source_sets and grid and game_stints is None:
        sets = [(t, 0, False, None) for t in COMPOUNDS.values()]
    profile = rates[surface]
    pace = next((p for _, p, _ in profile.values() if p), None)
    changes = (
        weather_laps(
            raw.get("weatherOutlook", ()), lap, car.get("currentMs", 0), pace, total
        )
        if pace
        else {}
    )
    surfaces = [surface] * total
    for at, new in sorted(changes.items()):
        surfaces[at - 1 :] = [new] * (total - at + 1)
    requested = (raw.get("gridStart") or tyre) if grid else None
    start = requested or tyre
    stops = (frame or {}).get("acceptedStops")
    planned = ((frame or {}).get("preRace") or {}).get("plans") or []
    if grid and stops is None and planned:
        start, stops = planned[0]["start"], planned[0]["stops"]
        if requested and start != requested:
            start, stops = requested, None
    if game_stints is not None:
        if not game_stints:
            return {
                "onGrid": True,
                "total": total,
                "segments": [],
                "durationMs": None,
                "history": [],
                **fuel_estimate(profiles, surfaces, 0, car),
            }
        start = game_stints[0][0]
        if raw.get("gridStart") and raw["gridStart"] != start:
            return None
        stops = []
        at = 0
        for (_, length), (next_tyre, _) in pairwise(game_stints):
            at += length
            stops.append({"lap": at, "tyre": next_tyre})
    conditional = (
        grid
        and game_stints is None
        and race_kind(raw) is None
        and total > 5
        and not any(surfaces)
    )
    used_before = set(raw.get("usedBefore", ()))
    needs_change = (
        not any(surfaces) and not used_before and (conditional or two_dry_required(raw))
    )
    min_stints = max(1, minimum_sets(raw) - raw.get("previousSets", 0)) if grid else 1
    monaco = min_stints == 3
    required = (
        tuple(tuple(group) for group in raw.get("requiredTyres", ()))
        if not any(surfaces)
        else ()
    )
    required = tuple(g for g in required if not used_before.intersection(g))
    if (
        len(used_before) == 1
        and not any(surfaces)
        and two_dry_required(raw)
        and not used_before.intersection(("I", "W"))
    ):
        required += (tuple(t for t in "SMH" if t not in used_before),)
    if grid and stops is not None and required:
        used = {start} | {s["tyre"] for s in stops}
        if any(not used.intersection(group) for group in required):
            stops = None
    if grid and stops is not None and len(stops) + 1 < min_stints:
        stops = None
    if grid and needs_change and stops is not None:
        compounds = {start} | {s["tyre"] for s in stops if 0 < s["lap"] < total}
        if (
            not compounds.intersection({"I", "W"})
            and len(compounds & {"S", "M", "H"}) < 2
        ):
            stops = None
    if game_stints is not None and stops is None:
        return None
    sprint_plan = None
    if grid and (stops is None or conditional):
        inventory = []
        metrics = {}
        fitted_first = None
        for t, worn, fitted, life in sets:
            target = 1 if t == "I" else 2 if t == "W" else 0
            rate, base, slope = rates[target][t]
            _, _, offset = reference(t, target)
            # Common time offsets cancel when ranking plans with equal race distance.
            metrics[t] = (t, base or 100000 + offset, slope)
            sample = profiles.get(target, {}).get("tyres", {}).get(t, {})
            verified = set_life(
                sample, worn, life, car.get("wheelWear") if fitted else None
            )
            usable = (
                min(total, max(0, int((75 - worn) / rate)))
                if verified is None
                else verified
            )
            wear_offset = round(worn / rate * slope)
            entry = (t, min(usable, life) if life is not None else usable, wear_offset)
            inventory.append(entry)
            if fitted and requested == t:
                fitted_first = entry

        def grid_choice(change_required):
            plans = schedules(
                total,
                tuple(inventory),
                tuple(sorted(metrics.values())),
                tuple(surfaces),
                pit_ms,
                change_required,
                min_stints,
                fitted_first,
                True,
                required,
            )
            return next(
                (p for p in plans if not requested or p["start"] == requested), None
            )

        if stops is None:
            choice = grid_choice(needs_change)
            if not choice:
                return {
                    "onGrid": True,
                    "total": total,
                    "segments": [],
                    "durationMs": None,
                    "history": [],
                    **fuel_estimate(profiles, surfaces, 0, car),
                }
            start, stops = choice["start"], choice["stops"]
        if conditional:
            alternative = grid_choice(False)
            if alternative and (alternative["start"], alternative["stops"]) != (
                start,
                stops,
            ):
                sprint_plan = {
                    "start": alternative["start"],
                    "stops": alternative["stops"],
                }
    if (
        not grid
        and frame
        and frame.get("automaticStrategy")
        and (frame.get("pendingPitReview") or frame.get("awaitingStint"))
    ):
        return None
    if stops is None and (frame or {}).get("automaticStrategy"):
        return None
    if stops is None:
        forecast = (frame or {}).get("forecast") or {}
        choice = next(
            (
                p
                for p in forecast.get("plans", ())
                if p["id"] == forecast.get("recommended")
            ),
            {},
        )
        stops = choice.get("stops")
    if not start or stops is None:
        return None
    start_x = lap - 1
    if not grid and raw.get("length") and car.get("distance") is not None:
        start_x += max(0, min(0.999, car["distance"] / raw["length"]))
    stints = [(start_x, start)] + [
        (s["lap"], s["tyre"]) for s in stops if start_x < s["lap"] < total
    ]
    if any(b <= a for (a, _), (b, _) in pairwise(stints)):
        return None
    segments = []
    for index, (at, t) in enumerate(stints):
        end = stints[index + 1][0] if index + 1 < len(stints) else total
        fitted_stint = index == 0 and t == tyre
        available = [
            s
            for s in sets
            if s[0] == t
            and (not s[2] or fitted_stint or (grid and game_stints is None))
            and (game_stints is None or s[1] < 100)
        ]
        chosen = min(
            available,
            key=lambda s: (
                fitted_stint and not s[2],
                s[3] is not None and s[3] < end - at,
                s[1],
            ),
            default=None,
        )
        if game_stints is not None and chosen is None:
            return None
        initial = fitted_stint and (not grid or chosen is not None and chosen[2])
        if chosen:
            sets.remove(chosen)
        wheels = car.get("wheelWear") if initial else None
        worn = sum(wheels) / 4 if wheels else chosen[1] if chosen else 0
        # Used replacement sets have a measured wear percentage but no age counter.
        rate = rates[surfaces[int(at)]][t][0]
        set_age = age if initial and age is not None else worn / rate
        points = []

        points.append(projected_point(at, worn, set_age, rates[surfaces[int(at)]][t]))
        for n in range(int(at) + 1, end + 1):
            condition = surfaces[n - 1]
            worn += rates[condition][t][0] * (n - max(at, n - 1))
            points.append(
                projected_point(n, worn, set_age + n - int(at) - 1, rates[condition][t])
            )
        sample = profiles.get(surfaces[int(at)], {}).get("tyres", {}).get(t, {})
        constraint = set_life(
            sample, chosen[1] if chosen else 0, chosen[3] if chosen else None, wheels
        )
        if fitted_stint and frame and frame.get("fittedLife") is not None:
            constraint = frame["fittedLife"]
        segments.append(
            {
                "tyre": t,
                "start": at,
                "end": end,
                "points": points,
                "limitLaps": constraint,
                "measuredLaps": sample.get("wearLaps", 0),
            }
        )
    # Price extra mass only when same-age runs isolated a positive kg sensitivity.
    load = ((frame or {}).get("fuelProjection") if not grid else None) or fuel_estimate(
        profiles, surfaces, start_x, car
    )
    mass = (load.get("fuel") or {}).get("kg") if grid else car.get("fuelKg")
    elapsed = 0
    for segment in segments:
        for (left, _, _), (right, _, ms) in pairwise(segment["points"]):
            if ms is None:
                elapsed = None
                break
            profile = profiles.get(surfaces[int(left)], {})
            metric = profile.get("tyres", {}).get(segment["tyre"], {})
            if mass is not None and profile.get("kgPerLap"):
                if (
                    grid
                    and metric.get("fuelEffectMsKg")
                    and metric.get("referenceKg") is not None
                ):
                    ms += round(
                        (mass - metric["referenceKg"]) * metric["fuelEffectMsKg"]
                    )
                mass -= (right - left) * profile["kgPerLap"]
            elapsed += (right - left) * ms
        if elapsed is None:
            break

    history = []
    begin = 1
    for end, code in car.get("stints", ()):
        if end == 255 or end >= lap:
            break
        if code in COMPOUNDS and end >= begin:
            change = next((r for r in red_changes if r["lap"] == end+1), None)
            # Do not count suspended laps as running on the original set.
            row = {"tyre": COMPOUNDS[code], "start": begin, "end": change["suspended"] if change else end}
            if change:
                row["restartLap"] = change["lap"]
            history.append(row)
        begin = end + 1
    return {
        "history": history,
        "projectionBasis": projection_basis(raw, source_sets),
        **load,
        "rule": (
            "Monaco · 3 sets"
            if monaco
            else "GP assumed · 2 dry compounds"
            if conditional
            else "Dry GP · 2 compounds"
            if needs_change
            else None
        ),
        **({"sprintAlternative": sprint_plan} if sprint_plan else {}),
        "onGrid": grid,
        "total": total,
        "segments": segments,
        "durationMs": round(elapsed + (len(segments) - 1) * pit_ms)
        if elapsed is not None
        else None,
    }
