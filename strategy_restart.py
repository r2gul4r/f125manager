"""Recover confirmed red-flag tyre changes when session history replaces a set.

The recorded UDP packets remain authoritative. A restart boundary is only a
strategy view, never a measured pit lane visit or a source of pit loss samples.
"""

from live_timing import COMPOUNDS, legal_finish, surface_for


def fitted(car):
    idx = [
        n
        for n, row in enumerate(car.get("tyreSets", ()))
        if row[5] and row[0] == car.get("compound") and row[0] in COMPOUNDS
    ]
    return idx[0] if len(idx) == 1 else None


def with_history(car, restarts):
    if not restarts or not car.get("stints"):
        return car
    sets = list(car["stints"])
    for change in restarts:
        if len(sets) - 1 >= (car.get("pitStops") or 0):
            break
        pos = change["visit"] - 1
        at = change["lap"]
        if (
            car.get("slot") != change["player"]
            or car["lap"] < at
            or pos < 0
            or pos >= len(sets)
            or sets[pos][1] != change["after"]
            or sets[pos][0] < at
            or (pos and sets[pos - 1][0] >= at - 1)
        ):
            continue
        # Only a restart boundary is known. Never report an inferred pit time.
        sets.insert(pos, (at - 1, change["before"]))
    if len(sets) == len(car["stints"]):
        return car
    return {**car, "stints": sets}


def strategy_view(raw, changes):
    if not changes:
        return raw
    cars = [
        with_history(c, changes) if c["slot"] == raw.get("player") else c
        for c in raw["cars"]
    ]
    return {**raw, "cars": cars}


def completed_last_set(raw, frame, plan):
    """Allow acknowledgement without pricing traffic on a standing restart.

    Only the last already planned compound can be acknowledged here. Leave
    timing-dependent changes to the normal comparison when the gaps arrive.
    """
    if (
        not plan
        or not plan.stops
        or frame.get("forecast")
        or frame.get("paused")
        or frame.get("awaitingStint")
        or not frame.get("stintHistoryReady")
        or not frame.get("automaticStrategy")
        or not frame.get("pendingPitReview")
        or not frame.get("canPlan")
        or frame.get("flag") != "TRACK CLEAR"
        or frame.get("forecastWait")
        not in ("Waiting for timing gaps", "Waiting for pace")
        or "serve_penalty" in frame.get("raceAdvice", {})
    ):
        return False
    change = frame["restartServices"][-1]
    lap = change["lap"]
    basis = plan.evidence or {}
    if (
        not basis.get("automatic")
        or lap != frame["lap"]
        or len(plan.stops) != change["visit"]
        or basis.get("measuredStints") != change["visit"] - 1
        or plan.stops[-1][1] != COMPOUNDS[change["after"]]
        or (frame.get("fittedLife") or 0) < raw["totalLaps"] - lap + 1
    ):
        return False
    if raw.get("weather") not in range(6):
        return False
    surface = surface_for(raw["weather"])
    family = 2 if change["after"] == 8 else 1 if change["after"] == 7 else 0
    if family != surface or any(
        n > 0
        and w in range(6)
        and surface_for(w) != surface
        and (w < 3 or chance >= 50)
        for n, w, chance in raw.get("weatherOutlook", ())
    ):
        return False
    current = next((c for c in raw["cars"] if c["slot"] == change["player"]), None)
    return bool(
        current
        and current.get("compound") == change["after"]
        and fitted(current) == change["newSet"]
        and not current.get("pit")
        and legal_finish(raw, current, [])
    )


class RestartLedger:
    def __init__(self):
        self.identity = None
        self.before = None
        self.confirmed = []

    def rewind(self, target):
        self.before = None
        # A flashback to after lights-out should retain the verified change.
        self.confirmed = [
            r for r in self.confirmed if target is not None and r["tick"] <= target
        ]

    def update(self, raw, car, plan):
        identity = (raw.get("format"), raw.get("track"), raw["uid"], car["slot"])
        tick = raw.get("timingFrame")
        if identity != self.identity:
            self.identity = identity
            self.before = None
            self.confirmed = []
        if tick is None:
            return []
        if plan and plan.evidence:
            for change in plan.evidence.get("restartServices", ()):
                if (
                    change["player"] == car["slot"]
                    and change["tick"] <= tick
                    and change not in self.confirmed
                ):
                    self.confirmed.append(change)
        control = next(
            (e for e in raw.get("events", ()) if e[1] in ("RDFL", "LGOT")), None
        )
        if control and not car.get("pit") and car.get("result") == 2:
            current = with_history(car, self.confirmed)
            stints = current.get("stints") or ()
            compound = current.get("compound")
            visits = current.get("pitStops")
            slot = fitted(current)
            if (
                slot is not None
                and visits is not None
                and stints
                and tuple(stints[-1]) == (255, compound)
            ):
                if (
                    control[1] == "RDFL"
                    and control[3] == car["lap"]
                    and len(stints) == visits + 1
                ):
                    if not self.before or self.before["flag"] != control[0]:
                        self.before = {
                            "flag": control[0],
                            "tyre": compound,
                            "set": slot,
                            "visits": visits,
                            "prefix": stints[:-1],
                            "suspended": car["lap"],
                        }
                elif control[1] == "LGOT" and self.before:
                    old = self.before
                    restart = control[3]
                    if (
                        control[0] > old["flag"]
                        and restart == car["lap"]
                        and restart > old["suspended"]
                        and visits == old["visits"] + 1
                        and stints[:-1] == old["prefix"]
                        and compound != old["tyre"]
                        and slot != old["set"]
                    ):
                        self.confirmed.append(
                            {
                                "player": car["slot"],
                                "visit": visits,
                                "suspended": old["suspended"],
                                "lap": restart,
                                "before": old["tyre"],
                                "after": compound,
                                "oldSet": old["set"],
                                "newSet": slot,
                                "tick": tick,
                            }
                        )
                        self.before = None
                    elif car["lap"] > restart or len(stints) > old["visits"] + 1:
                        self.before = None
        return list(self.confirmed)
