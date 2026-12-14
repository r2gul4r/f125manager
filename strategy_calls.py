"""Compare observed changes with the race state at explicit plan acceptance."""

from dataclasses import replace

import f125_core
import strategy_comparison
import strategy_conditions
from voice.queries import unserved_stops


def proposal(frame):
    forecast = frame.get("forecast") or {}
    late = forecast.get("lateStint")
    if late:
        return {
            **late,
            "kind": "late_" + late["action"],
            "target": late["rival"],
            "strong": True,
            "at": late["lap"],
        }
    tactic = forecast.get("tactic")
    if tactic and (tactic["strong"] or tactic["kind"] == "weather_bridge"):
        best = next(
            (p for p in forecast["plans"] if p["id"] == forecast.get("recommended")),
            None,
        )
        if not best or best.get("stops", [])[:1] != [
            {"lap": tactic["at"], "tyre": tactic["tyre"]}
        ]:
            return None
    if tactic:
        return {**tactic, "action": "box" if tactic["at"] == frame["lap"] else "stay"}
    return None


def observed(frame):
    player = frame["cars"][frame["player"]]
    gap = player.get("gapMs")
    return {
        "surface": frame.get("weather", {}).get("surface"),
        "flag": frame.get("flag"),
        "lap": frame["lap"],
        "visits": player.get("pitStops"),
        "timedLap": next(
            (
                [n, ms]
                for n, ms, status in reversed(frame.get("paceHistory", ()))
                if status == "Valid"
            ),
            None,
        ),
        "measuredStints": len(frame.get("observedStints", ())),
        "lifeEnd": frame["lap"] + frame["fittedLife"]
        if frame.get("fittedLife") is not None
        else None,
        "tyre": player.get("tyre"),
        "wheelWear": player.get("wheelWear"),
        "position": player.get("position"),
        "field": {
            c["code"]: [
                c.get("pitStops"),
                c.get("tyre"),
                c.get("pit"),
                c["gapMs"] - gap
                if c.get("gapMs") is not None and gap is not None
                else None,
            ]
            for c in frame["cars"]
            if c.get("code") and c.get("timingLap") == player.get("timingLap")
        },
        "signal": signal(proposal(frame)),
    }


def signal(call):
    return [call["kind"], call.get("target"), call["tyre"]] if call else []


def accepted(plan, frame):
    if not 0 <= frame.get("player", -1) < len(frame.get("cars", ())):
        return plan
    evidence = observed(frame)
    if plan.evidence and "acceptedLap" in plan.evidence:
        evidence["acceptedLap"] = plan.evidence["acceptedLap"]
    return replace(plan, evidence=evidence)


def remaining_stops(frame, plan):
    basis = plan.evidence or {}
    if basis.get("automatic"):
        history_count = basis["measuredStints"]
        served = max(history_count, len(frame.get("observedStints", ())))
        return plan.wire()["stops"][served:]
    future, _, _ = unserved_stops(frame, plan.wire())
    start = basis.get("acceptedLap", basis.get("lap", 0))
    future = [s for s in future if s["lap"] >= start]
    observed_stints = frame.get("observedStints", ())
    later = (
        [s for s in observed_stints if s["lap"] >= start]
        if "acceptedLap" in basis
        else observed_stints[basis.get("measuredStints", 0) :]
    )
    for stop in later:
        if (
            (stop["lap"], stop["tyre"]) not in plan.stops
            and future
            and future[0]["tyre"] == stop["tyre"]
            and abs(future[0]["lap"] - stop["lap"]) <= 2
        ):
            future = future[1:]
    return future


def usable_direction(row):
    return bool(
        row
        and row.get("directionAvailable")
        and row.get("compoundRuleMet", True)
        and not row.get("tyreIssues")
        and not row.get("lifeShortfall")
        and len(row["stops"]) <= 8
    )


def defend_fitted_set(frame, first, pick):
    """A nominal life estimate alone cannot justify surrendering track position."""
    forecast = frame["forecast"]
    if not (forecast.get("canStretchFittedSet") and frame.get("wearObserved")
            and forecast.get("acceptedMs") is not None and pick.get("scenarioRanks")):
        return False
    measured = frame.get("measuredWearLife")
    # With a fresh set or missing clean laps, only defer a stop if the
    # game's estimate still reaches the next lap's review with life to spare.
    if measured is None and frame["fittedLife"] <= 1:
        return False
    if measured is not None and measured < first - frame["lap"] + 1:
        return False
    if forecast.get("acceptedExpectation") and pick.get("expectation"):
        return forecast["acceptedExpectation"]["rank"] <= pick["expectation"]["rank"] + 1e-9
    battle = forecast.get("lateStint")
    if first == frame["totalLaps"] and battle and battle["boxFinish"] < battle["stayFinish"]:
        return False
    hold = f125_core.compare_attack(forecast["acceptedMs"], forecast["rankBoundaries"], [])["holdRanks"]
    pit = pick["scenarioRanks"]
    return hold[2] < pit[2] and sum(hold) <= sum(pit)


def neutral_pit_choice(frame, future, recovery=None, *, rejected=None):
    """Compare complete, traffic-priced schedules when no paired error profile exists."""
    fc = frame["forecast"]
    exits = fc.get("tyreExits", [])
    lap = frame["lap"]
    if not exits:
        return None
    if recovery is not None:
        future = recovery["stops"]
        hold_ms, hold_ranks = recovery["remainingMs"], recovery["scenarioRanks"]
    else:
        if fc.get("acceptedMs") is None or fc.get("rankBoundaries") is None:
            return None
        hold_ms = fc["acceptedMs"]
        hold_ranks = f125_core.compare_attack(hold_ms, fc["rankBoundaries"], [])["holdRanks"]
    now_exit = exits[0]
    if future:
        offset = future[0]["lap"] - lap
        if not 0 < offset < len(exits):
            return None
        hold_exit = exits[offset]
    else:
        hold_exit = {"position": frame["cars"][frame["player"]]["position"], "trafficAhead": []}
    waits = [(hold_ms, hold_ranks, hold_exit, future, recovery)]
    options = [row for row in fc.get("neutralOptions", ()) if usable_direction(row)]
    for row in options:
        if row["stops"][0]["lap"] != lap + 1 or len(exits) < 2:
            continue
        # Give waiting the cheaper stop too if the neutralisation lasts another lap.
        saved = max(0, exits[1]["lossMs"] - now_exit["lossMs"])
        time = row["remainingMs"] - saved
        ranks = f125_core.compare_attack(time, row["responseRanksAtMs"], [])["holdRanks"]
        waits.append((time, ranks, exits[1], row["stops"], row))

    if "_rankCases" in fc:
        return strategy_comparison.neutral_choice(frame, options, waits, rejected)

    def price_against_wait(row, wait):
        time, ranks, rejoin, stops, incumbent = wait
        pit = row["scenarioRanks"]
        if row["remainingMs"] >= time or any(a > b for a, b in zip(pit, ranks, strict=True)):
            return None
        risk = strategy_comparison.delay_exposure(fc, stops, row, incumbent)
        guarded = row["remainingMs"]
        if risk and risk["guardMs"]:
            guarded += risk["guardMs"]
            pit = f125_core.compare_attack(guarded, row["responseRanksAtMs"], [])["holdRanks"]
            if guarded >= time or any(a > b for a, b in zip(pit, ranks, strict=True)):
                frame["neutralDelayCheck"] = {**risk, "blocked": True, "stops": row["stops"]}
                return None
        reaction = strategy_comparison.reaction_check(fc, stops, row, incumbent)
        if reaction and reaction["blocked"]:
            frame["neutralResponseCheck"] = {**reaction, "stops": row["stops"], "wait": stops}
            return None
        if len(row["stops"]) > len(stops) and pit[2] >= ranks[2]:
            return None
        # A crowded/worse rejoin needs a finish-position gain in a paired scenario.
        if pit == ranks and (now_exit["position"] > rejoin["position"]
                             or len(now_exit["trafficAhead"]) > len(rejoin["trafficAhead"])):
            return None
        return pit[2], sum(pit), len(row["stops"]), guarded

    # Rank survivors on the same guarded costs used to qualify them.
    # Each wait is a separate alternative. Do not add the debits together.
    best = best_price = None
    for row in options:
        if row["stops"][0]["lap"] != lap:
            continue
        prices = [price_against_wait(row, wait) for wait in waits]
        if None in prices:
            if rejected is not None:
                rejected.add(strategy_comparison.key(row))
            continue
        worst = max(prices)
        if best_price is None or worst < best_price:
            best, best_price = row, worst
    return best


def recovery_choice(rows):
    # With no executable incumbent, every legal path competes on its
    # expected finish. Fewer stops break ties without vetoing a better rank.
    if all(row.get("expectation") for row in rows):
        return min(rows, key=strategy_comparison.expected_order)
    fewest = min(len(row["stops"]) for row in rows)
    basic = [row for row in rows if len(row["stops"]) == fewest]
    return min(basic,key=race_value) if all(r.get("scenarioRanks") for r in basic) else min(
        basic,key=lambda r:(r["remainingMs"],r["id"]!="Base"))


def race_value(row):
    """Lower is better. Scenario counts are stress tests, not probabilities."""
    if row.get("expectation"):
        return strategy_comparison.expected_order(row)
    ranks=row.get("scenarioRanks") or [0]*5
    return (sum(ranks),max(ranks),ranks[2],-ranks.count(1),-sum(rank<=3 for rank in ranks),
            len(row["stops"]),row["remainingMs"],row["id"]!="Base")


def decision_metrics(row,forecast,position):
    ranks=row.get("scenarioRanks")
    if not ranks:
        return {}
    metrics={"scenarios":ranks,"central":ranks[2],"best":min(ranks),"worst":max(ranks),
             "wins":ranks.count(1),"podiums":sum(r<=3 for r in ranks),
             "defended":sum(r<=position for r in ranks),"remainingMs":row["remainingMs"],
             "costs":row.get("timeCostsMs")}
    if row.get("expectation"):
        metrics.update(expectation=row["expectation"], rankModel=forecast["rankModel"])
        if forecast.get("acceptedExpectation"):
            metrics["holdExpectation"] = forecast["acceptedExpectation"]
    if forecast.get("acceptedMs") is not None and forecast.get("rankBoundaries") is not None:
        hold=f125_core.compare_attack(forecast["acceptedMs"],forecast["rankBoundaries"],[])["holdRanks"]
        metrics.update(hold=hold,gainMs=forecast["acceptedMs"]-row["remainingMs"],
                       places=hold[2]-ranks[2])
    return metrics


def weather_choice(frame, future, short):
    """Compare an immediate switch, a one-lap delay and the legal incumbent."""
    fc, lap = frame["forecast"], frame["lap"]
    proof = fc["weatherEvidence"]
    options = [row for row in fc.get("weatherOptions", ()) if usable_direction(row)]
    def at(n):
        return min((r for r in options if r["stops"] and r["stops"][0]["lap"] == n),
                   key=race_value, default=None)
    now, delay = at(lap), at(lap + 1)
    stay = next((r for r in options if not r["stops"]), None)
    waits = [r for r in (delay, stay) if r]
    if fc.get("acceptedAvailable") and not short and fc.get("acceptedMs") is not None:
        ranks = f125_core.compare_attack(fc["acceptedMs"], fc["rankBoundaries"], [])["holdRanks"]
        incumbent = {"stops": future, "remainingMs": fc["acceptedMs"],
                     "scenarioRanks": ranks, "id": "Accepted"}
        if fc.get("acceptedExpectation"):
            incumbent["expectation"] = fc["acceptedExpectation"]
        if not future or future[0]["lap"] > lap:
            waits.append(incumbent)
    sector = proof.get("sectorGainMs") or 0
    majority = (proof.get("targetCars", 0) >= 2
                and 2 * proof["targetCars"] > proof["visibleCars"])
    crisis = proof.get("slickEmergency") or proof.get("gripLoss")
    # A fresh-set delta is an estimate, not measured field pace. Require
    # enough benefit over this stint to pay for a stop, or to improve
    # an already-due stop, plus the paired time and position check below.
    covers_service = False
    if now:
        target = now["stops"][0]["tyre"]
        delta = proof.get("setDeltaMs", {}).get(target, 0)
        until = (now["stops"][1]["lap"] if len(now["stops"]) > 1 else frame["totalLaps"])
        service = now["timeCostsMs"]["pit"] / len(now["stops"])
        already_due = future and future[0]["lap"] <= lap + 1
        covers_service = delta < 0 and (-delta * (until-lap) > service or
                         (already_due and -delta > (fc.get("passingCostMs") or 1000)))
    if now and now.get("expectation") and all(r.get("expectation") for r in waits):
        waiting = min(waits, key=race_value, default=None)
        beats_wait = not waiting or race_value(now) < race_value(waiting)
    else:
        waiting = min(waits, key=lambda r: (sum(r["scenarioRanks"]), r["scenarioRanks"][2],
                                            r["remainingMs"]), default=None)
        beats_wait = now and all(now["remainingMs"] < wait["remainingMs"]
                                 and sum(now["scenarioRanks"]) <= sum(wait["scenarioRanks"])
                                 and now["scenarioRanks"][2] <= wait["scenarioRanks"][2]
                                 for wait in waits)
    if not now:
        reason = "no_suitable_set"
    elif crisis:
        reason = "grip_loss" if proof.get("gripLoss") else "slicks_in_standing_water"
    elif proof.get("returnsSoon") and sector <= 500:
        reason = "short_shower"
    elif sector < -500:
        reason = "fitted_faster"
    elif sector <= 500 and not majority and not covers_service:
        reason = "crossover_unconfirmed"
    elif not beats_wait:
        reason = "wait_advantage"
    else:
        reason = ("sector_advantage" if sector > 500 else
                  "field_switched" if majority else "set_advantage")
    box = reason in ("grip_loss", "slicks_in_standing_water", "sector_advantage", "field_switched", "set_advantage")
    def summary(row):
        return ({"remainingMs": row["remainingMs"], "rank": row["scenarioRanks"][2],
                 "stops": row["stops"]} if row else None)
    frame["weatherReview"] = {"reason": reason, "box": box, "now": summary(now),
                              "delay": summary(delay), "stay": summary(stay),
                              "bestWait": summary(waiting)}
    if box:
        return now
    return None


def service_pending(car, completed):
    # Lap data can report a completed service before session history changes.
    # Red-flag tyre changes can add stints without adding pit lane visits.
    return (car.get("pitStops") or 0) > completed


def rain_watch(frame, stops):
    """The next wet set is provisional on a dry circuit, even if the ETA drops out."""
    fc = frame.get("forecast") or {}
    start = fc.get("rainFromLap")
    if (not stops or stops[0]["tyre"] not in ("I", "W")
            or fc.get("weatherEvidence") or frame.get("awaitingStint")
            or frame["cars"][frame["player"]].get("tyre") not in ("S", "M", "H")
            or frame.get("fittedLife") in (0, 1) or frame.get("measuredWearLife") == 0
            or (not start and (frame.get("weather") or {}).get("surface") != "Dry")
            or frame.get("flag") == "RED" or frame.get("raceFinished")):
        return None
    if start is not None and not frame["lap"] < start <= frame["totalLaps"]:
        return None
    return {"lap": start, "tyre": stops[0]["tyre"]}


def automatic_strategy(frame, plan):
    forecast = frame.get("forecast")
    frame["strategyCall"] = None
    frame["holdingPlan"] = plan is not None
    lap = frame["lap"]
    basis = (plan.evidence or {}) if plan else {}
    me = frame["cars"][frame["player"]]
    history = frame.get("observedStints", [])
    if (frame.get("stintHistoryReady") is False or service_pending(me, len(history))
            or (history and history[-1]["tyre"] != me["tyre"])):
        frame["awaitingStint"] = True
        return
    if basis.get("automatic") and (
        len(history) < basis["measuredStints"]
        or (not history and basis.get("tyre") != me["tyre"])
    ):
        frame["awaitingStint"] = True
        return
    future = remaining_stops(frame, plan) if plan else []
    managed = bool(basis.get("automatic"))
    delivered = len(history) - basis.get("measuredStints", 0)
    # The history packet can arrive well before the first priced out-lap.
    # Never announce the sliced schedule until the new stint has been evaluated and saved.
    new_stint = managed and delivered > 0
    last_stop_due = managed and len(future) == 1 and future[0]["lap"] - lap <= 3
    missed = bool(managed and future and future[0]["lap"] < lap)
    if new_stint or last_stop_due or missed:
        # An unserved first stop is still outstanding. Do not promote the
        # second compound while waiting for an executable replacement.
        frame["pendingPitReview"] = True
    if managed and not new_stint and (watch := rain_watch(frame, future)):
        frame["rainWatch"] = watch
    if not forecast or frame.get("paused") or not forecast.get("inventoryKnown"):
        return
    rows = [p for p in forecast["plans"] if usable_direction(p)]
    base = forecast.get("basePlan")
    if usable_direction(base):
        rows.append(base)
    if forecast.get("weatherEvidence"):
        rows.extend(r for r in forecast.get("weatherOptions", ()) if usable_direction(r))
    elif "searchOptions" in forecast:
        extra = forecast["searchOptions"]
        rows.extend(r for r in extra if usable_direction(r))
        rows = strategy_comparison.distinct(rows)
        frame["candidateSearch"]={"generated":len(extra), "legalDistinct":len(rows)}
    approach = frame.get("pitApproach") or {}
    late = bool(approach.get("late"))
    if late:
        # A stop already announced earlier this lap remains in force.
        # Never replace it at the lane marker with a different compound.
        actionable = [r for r in rows if not r["stops"] or r["stops"][0]["lap"] > lap
                      or r["stops"][:1] == future[:1]]
        if len(actionable) < len(rows):
            frame["entryDeferred"] = True
        rows = actionable
    if not rows or ((new_stint or last_stop_due) and frame.get("fittedLife") is None):
        if not rows and forecast.get("acceptedAvailable") is False:
            frame["pendingPitReview"] = True
            frame["planUnavailable"] = True
        return
    if last_stop_due and not (new_stint or missed):
        frame.pop("pendingPitReview", None)
    if new_stint:
        frame["stintCheckpoint"] = True
    expected = (
        plan.wire()["stops"][basis["measuredStints"] : len(history)] if managed else []
    )
    deviation = (
        managed
        and delivered > 0
        and (
            len(expected) != delivered
            or any(
                old["tyre"] != actual["tyre"] or abs(old["lap"] - actual["lap"]) > 2
                for old, actual in zip(expected, history[-delivered:])
            )
        )
    )
    first = future[0]["lap"] if future else frame["totalLaps"]
    life = frame.get("fittedLife")
    rain = (frame.get("rainWatch") or {}).get("lap")
    if rain and first <= lap and not me.get("pit") and life is not None and life >= rain - lap:
        # A wet stop can wait only with a credible forecast and enough life
        # to reach it. An expired price must never be announced or scored.
        frame.update(pendingPitReview=True, holdReason="awaiting_crossover",
                     pendingCrossover=future[0])
        return
    needed = first - lap + 1
    short = life is not None and needed > max(1, life)
    # The in-game set countdown is a projection. If the measured limiting
    # wheel can cover this entire stint and the path remains legal, retain
    # that path as the incumbent. Otherwise a normal repair can be issued
    # just before evaluating an SC/VSC on the very same observation.
    if (managed and short and life > 0 and frame.get("wearObserved")
            and (frame.get("measuredWearLife") or 0) >= needed
            and forecast.get("canStretchFittedSet") and forecast.get("acceptedAvailable")
            and forecast.get("acceptedExpectation") and forecast.get("_holdTimes")):
        short = False
    tactic = forecast.get("tactic") or {}
    wet_stop = (
        next(
            (
                r
                for r in rows
                if r["stops"][:1] == [{"lap": lap, "tyre": tactic.get("tyre")}]
            ),
            None,
        )
        if (
            tactic.get("kind") == "weather_change"
            and tactic.get("strong")
            and tactic.get("at") == lap
            and tactic.get("tyre") != me["tyre"]
        )
        else None
    )
    if forecast.get("weatherEvidence"):
        wet_stop = weather_choice(frame, future, short)
        if late and wet_stop and wet_stop["stops"][:1] != future[:1]:
            frame["entryDeferred"] = True
            frame["weatherReview"].update(box=False, reason="entry_closed")
            wet_stop = None
        # Do not let ordinary pace optimisation bypass an unverified crossover.
        # An expired/illegal schedule or a required service still needs repair.
        if (not wet_stop and managed and forecast.get("acceptedAvailable")
                and not short and not deviation and first > lap and not new_stint):
            frame["_reviewReady"] = True
            return
        if not wet_stop:
            rows = [r for r in rows if r["id"] != "Weather" or not r["stops"]] or rows
    elif late and wet_stop and wet_stop["stops"][:1] != future[:1]:
        wet_stop = None
    # A rival pit or a damage update can reopen the current lap. Don't turn
    # a mid-lap drop in the game's life counter into a second routine call.
    if (managed and short and not new_stint and basis.get("lap")==lap
            and not wet_stop and first>lap and life>0 and frame.get("measuredWearLife")!=0
            and frame.get("flag") not in ("SC","VSC") and forecast.get("acceptedAvailable") is not False):
        return
    # Only repair a weather-incompatible replacement as it becomes due
    # and the current tyre family still matches the measured conditions.
    wrong_set = bool(managed and future and first <= lap and not forecast.get("weatherEvidence")
                     and any(n <= lap + 1 and t == future[0]["tyre"]
                             for n, _, t in forecast.get("acceptedSurfaceRisk", ())))
    emergency = (
        wet_stop is not None or short or wrong_set or forecast.get("acceptedAvailable") is False
    )
    # No speculative change inside the notice window. Weather and an infeasible
    # accepted stint are re-evaluated immediately, including after an off-plan stop.
    locked = managed and future and 0 <= first - lap <= 3
    frame["pitLocked"] = bool(locked)
    if frame.get("_lapReviewed") and managed and not new_stint and not wet_stop:
        return
    frame["_reviewReady"] = True
    finish_options = [row for row in rows if not row["stops"]] if (
        last_stop_due and not wet_stop and not forecast.get("compoundChangeRequired")
        and life >= frame["totalLaps"] - lap + 1
    ) else []
    recovered = bool(finish_options and basis.get("changeReason") == "tyre_life")
    if (
        managed
        and not deviation
        and wet_stop
        and future[:1] == wet_stop["stops"][:1]
        and forecast.get("acceptedAvailable")
    ):
        return
    neutral_opportunity = frame.get("flag") in ("SC", "VSC") and frame.get(
        "flag"
    ) != basis.get("flag")
    errors = frame.get("strategyError") or {}
    measured = tuple(errors.get(k) for k in ("paceMs", "exitMs", "paceTail", "exitTail"))
    if (managed and frame.get("flag") in ("SC", "VSC") and first != lap
            and not (new_stint or (emergency and first >= lap) or wet_stop or me.get("pit") or frame.get("raceFinished"))
            and tactic.get("kind") != "avoid_double_stack"):
        # A missed call cannot be used as the waiting baseline. Price the feasible
        # replacement schedule before publishing it or renewing the box call.
        recovery = None
        if first < lap:
            waiting = [r for r in rows if not r["stops"] or r["stops"][0]["lap"] > lap]
            timely = [r for r in waiting if not r["stops"] or r["stops"][0]["lap"] >= lap + 3]
            if waiting:
                recovery = recovery_choice(timely or waiting)
                if not recovery.get("scenarioRanks"):
                    recovery = None
        rejected = set()
        neutral = None if late or (first < lap and not recovery) else neutral_pit_choice(
            frame, future, recovery, rejected=rejected
        )
        if neutral and "_rankCases" not in forecast and None not in measured and errors.get("exitScope")!="service-scenario":
            baseline=(recovery or {}).get("remainingMs",forecast.get("acceptedMs"))
            if baseline is None or baseline-neutral["remainingMs"]<=max(measured[:2]):
                rejected.add(strategy_comparison.key(neutral))
                neutral=None
        if neutral is not None:
            # A neutralisation is a Plan C contingency; use the regular commit/radio path.
            index = next(i for i, row in enumerate(forecast["plans"]) if row["id"] == "C")
            forecast["plans"][index] = {**neutral, "id": "C"}
            forecast["recommended"] = frame["autoUpdate"] = "C"
            frame["decisionMetrics"]=decision_metrics(neutral,forecast,me["position"])
            frame["updateReason"] = "neutral_pit"
            frame["holdingPlan"] = False
            return
        if rejected:
            # A missed call can appear as A, Base or an expanded search row.
            # When no immediate service beat a feasible replacement, repair
            # from those waiting plans. Never veto a forced, sole legal stop.
            if recovery:
                rows = waiting
            else:
                # A change of flag permits re-evaluating an immediate
                # service. Once it loses, the flag alone must not unlock
                # a different, later stop inside the notice window.
                neutral_opportunity = False
                rows = [row for row in rows if strategy_comparison.key(row) not in rejected]
            if not rows:
                frame["holdReason"] = "position_risk"
                return
    if managed and future and not (new_stint or emergency or deviation or recovered or first < lap or me.get("pit")):
        condition = strategy_conditions.observe(frame, basis)
        if condition:
            frame["conditionalPit"] = condition
            response = strategy_conditions.response(frame, rows, future)
            if response:
                # A verified cover / overcut can reopen the notice window.
                # The same revision drives display, audio and MFD selection.
                slot = next((i for i, row in enumerate(forecast["plans"]) if row["id"]=="C"), 0)
                label = forecast["plans"][slot]["id"]
                forecast["plans"][slot] = {**response, "id":label}
                forecast["recommended"] = frame["autoUpdate"] = label
                frame["decisionMetrics"] = decision_metrics(response,forecast,me["position"])
                frame.update(updateReason=condition["kind"], holdingPlan=False)
                return
    if locked and not (emergency or deviation or neutral_opportunity or recovered):
        if not finish_options:
            frame["holdReason"]="notice_locked"
            return
        # A tactical stop keeps its lock unless staying out wins the normal
        # race-position comparison beyond the measured prediction error.
        rows = finish_options
    timely = [r for r in rows if not r["stops"] or r["stops"][0]["lap"] >= lap + 3]
    if timely and not (wet_stop or neutral_opportunity):
        rows = timely
    elif (
        not timely
        and managed
        and not (emergency or deviation or neutral_opportunity or first < lap)
    ):
        return
    # A feasible incumbent is never discarded on this ordering alone.
    # Only use a new baseline after a forced change or a missed stop.
    # Missing a pit window can force a new lap, but it is not evidence
    # that another service is worthwhile. Use the best rank at the minimum
    # required stop count as a price anchor. Additional stops compete in
    # the same calibrated comparison as they do on an ordinary review.
    anchor = rows
    if managed and forecast.get("rankModel"):
        required = min(len(row["stops"]) for row in rows)
        anchor = [row for row in rows if len(row["stops"]) == required]
    default = recovery_choice(anchor)
    if new_stint and not future and not wet_stop and not short and forecast.get("acceptedAvailable"):
        default=next((r for r in rows if not r["stops"]),default)
    # On a different compound the existing future stops are still the incumbent.
    # Remove a redundant stop when the observed set can finish and achieves the
    # same or better places across all scenarios for less remaining race time.
    redundant = False
    if (
        deviation
        and future
        and not default["stops"]
        and forecast.get("acceptedAvailable")
    ):
        margin = (frame.get("strategyError") or {}).get("paceMs")
        if (
            margin is not None
            and forecast["acceptedMs"] - default["remainingMs"] > margin
        ):
            ranks = f125_core.compare_attack(
                forecast["acceptedMs"], forecast["rankBoundaries"], []
            )["holdRanks"]
            if default.get("expectation") and forecast.get("acceptedExpectation"):
                redundant = default["expectation"]["rank"] <= forecast["acceptedExpectation"]["rank"]
            else:
                redundant = all(
                    a <= b for a, b in zip(default["scenarioRanks"], ranks, strict=True)
                )
        # A driver may fit the final planned compound before its scheduled lap.
        # This is a fulfilled tyre target, even without a calibrated time margin.
        redundant |= len(future) == 1 and future[0]["tyre"] == me["tyre"]
    # A serviced last stop only means "finish on this set" if the freshly
    # mounted set can actually cover the remaining conditions and distance.
    needs_another_stop = new_stint and not future and usable_direction(base) and bool(default["stops"]) and (short or not forecast.get("acceptedAvailable"))
    repair = not managed or redundant or needs_another_stop or emergency or recovered or first < lap
    pick = wet_stop or default
    hold = pick["stops"] if repair else future
    hold_time = pick["remainingMs"] if repair else forecast.get("acceptedMs")
    bounds = pick.get("responseRanksAtMs") if repair else forecast.get("rankBoundaries")
    if (
        not wet_stop
        and hold_time is not None
        and bounds is not None
    ):
        candidates = rows
        if not repair and hold and hold[0]["lap"]>lap and not forecast.get("weatherEvidence"):
            wet = {"I","W"}
            pending_change = (me["tyre"] in wet) != (hold[0]["tyre"] in wet)
            if pending_change:
                # The crossover clock slides with the forecast. Keep the
                # committed bridge while the car still has usable grip.
                # Reopen immediately on real crossover or an equipment issue.
                candidates = [r for r in rows if r["stops"][:1]==hold[:1]]
                frame["pendingCrossover"] = hold[0]
            else:
                # A forecast can avoid an intermediate dry stop if the fitted
                # tyres can bridge the gap. Never advance a wet call on it.
                candidates = [r for r in rows if not r["stops"]
                              or (r["stops"][0]["tyre"] in wet)==(me["tyre"] in wet)
                              or r["stops"][0]["lap"]>first]
        reference = pick.get("referenceMs") if repair else forecast.get("acceptedReferenceMs")
        audit = {} if "searchOptions" in forecast and not repair else None
        comparison, better = strategy_comparison.compare(
            frame, candidates, hold, hold_time, bounds, reference, incumbent=pick if repair else None,
            display_audit=audit,
        )
        frame["decisionComparison"]=comparison
        if audit is not None:
            frame["shadow"] = audit
        convincing = (
            comparison.get("change")
            and better
            and (
                comparison.get("expected")
                or len(better["stops"]) <= len(hold)
                or (
                    comparison["clearedScenarios"] >= 3
                    and comparison["attackRanks"][2] < comparison["holdRanks"][2]
                )
            )
        )
        if convincing and (repair or changed_evidence(basis, observed(frame))):
            pick = better
        elif not repair:
            frame["holdReason"] = (
                "awaiting_crossover" if frame.get("pendingCrossover")
                else "position_risk" if comparison.get("responseRejected")
                else "no_alternative" if not comparison["evaluatedOptions"]
                else "insufficient_data" if not comparison["pricedOptions"]
                else "position_risk" if comparison.get("expected", {}).get("gain", 1) <= 0
                else "inside_error" if not comparison["aboveErrorOptions"]
                else "unchanged_evidence" if convincing else "position_risk"
            )
            return
    elif not repair:
        frame["holdReason"] = "no_price"
        return
    if (managed and short and not wet_stop and first >= lap
            and defend_fitted_set(frame, first, pick)):
        frame["wearHold"] = True
        return
    if managed and pick["stops"] == future:
        return
    frame["decisionMetrics"]=decision_metrics(pick,forecast,me["position"])
    label = {"Base": "A", "Weather": "C"}.get(pick["id"], pick["id"])
    if label.startswith("option-"):
        when = pick["stops"][0]["lap"] if pick["stops"] else frame["totalLaps"]
        target = (forecast.get("directionTarget") or (None,first))[1]
        label = "C" if len(pick["stops"])>max(1,len(future)) else "B" if when<target else "A"
        if not any(p["id"]==label for p in forecast["plans"]):
            label="A"
    if pick["id"] != label:
        index = next(i for i, p in enumerate(forecast["plans"]) if p["id"] == label)
        forecast["plans"][index] = {**pick, "id": label}
    forecast["recommended"] = label
    frame.pop("stintCheckpoint", None)
    frame["autoUpdate"] = label
    frame["updateReason"] = (
        "initial"
        if not managed
        else "weather"
        if wet_stop or wrong_set
        else "tyre_life_recovered"
        if recovered and not pick["stops"]
        else "observed_stop"
        if deviation or needs_another_stop
        else "tyre_life"
        if short
        else "inventory_or_rules"
        if emergency
        else "missed_stop"
        if first < lap
        else "neutral_pit" if neutral_opportunity and pick["stops"] and pick["stops"][0]["lap"]==lap
        else "position_gain"
    )
    frame["holdingPlan"] = False


def apply_strategy(frame, plan=None):
    if not frame or frame.get("player", -1) < 0:
        return
    call = proposal(frame)
    forecast = frame.get("forecast")
    frame["strategyCall"] = call
    if "serve_penalty" in frame.get("raceAdvice", {}):
        frame["strategyCall"] = None
        if forecast:
            forecast["recommended"] = None
        return
    if frame.get("automaticStrategy"):
        automatic_strategy(frame, plan)
        chosen = None
        if frame.get("autoUpdate") and forecast:
            chosen = next((r for r in forecast["plans"] if r["id"] == frame["autoUpdate"]), None)
        # The player can already be turning into the lane before UDP sets
        # pit=true. Don't issue a new near-term target or change the MFD in
        # these last seconds. Re-price from the next timing line or pit exit.
        if chosen and (frame.get("pitApproach") or {}).get("late"):
            before = remaining_stops(frame, plan) if plan else []
            after = chosen["stops"]
            if (before[:1] != after[:1] and (frame.get("entryDeferred") or
                    any(s["lap"] <= frame["lap"] + 1 for s in before[:1] + after[:1]))):
                frame.update(entryDeferred=True, pendingPitReview=True, holdingPlan=plan is not None)
                for field in ("autoUpdate", "updateReason", "decisionMetrics", "decisionComparison"):
                    frame.pop(field, None)
                forecast["recommended"] = None
        if chosen and frame.get("autoUpdate"):
            frame.pop("rainWatch", None)
            if watch := rain_watch(frame, chosen["stops"]):
                frame["rainWatch"] = watch
        if (
            plan
            and (plan.evidence or {}).get("automatic")
            and forecast
            and not frame.get("autoUpdate")
        ):
            future = remaining_stops(frame, plan)
            base = forecast.get("basePlan")
            if (
                frame.get("activeDirection") == "A"
                and usable_direction(base)
                and base["stops"] == future
            ):
                forecast["plans"][0] = {**base, "id": "A"}
            forecast["recommended"] = next(
                (
                    r["id"]
                    for r in forecast["plans"]
                    if r["id"] == frame.get("activeDirection") and r["stops"] == future
                ),
                None,
            )
        return
    direction = frame.get("activeDirection")
    if frame.get("directionMode") and not direction:
        return
    if plan is None or not forecast:
        return
    future = remaining_stops(frame, plan)
    rows = [p for p in forecast["plans"] if not p.get("codexExpired")]
    if direction:
        tactic = forecast.get("tactic") or {}
        crossover = (
            tactic.get("kind") == "weather_change"
            and tactic.get("strong")
            and tactic.get("at") == frame["lap"]
            and tactic.get("tyre") != frame["cars"][frame["player"]].get("tyre")
        )
        if crossover:
            stop = [{"lap": frame["lap"], "tyre": tactic["tyre"]}]
            wet = next(
                (
                    p
                    for p in rows
                    if p["id"] == "C" and usable_direction(p) and p["stops"][:1] == stop
                ),
                None,
            )
            if wet and direction != "C":
                index = next(
                    i for i, p in enumerate(forecast["plans"]) if p["id"] == direction
                )
                forecast["plans"][index] = {**wet, "id": direction}
                rows = forecast["plans"]
        rows = [p for p in rows if p["id"] == direction and usable_direction(p)]
        # The driver chose a policy. A change may only use that policy's schedule.
        forecast["recommended"] = direction if rows else None
        frame["holdingPlan"] = True
        frame["strategyCall"] = None
        if (
            not rows
            or rows[0]["stops"] == future
            or not forecast.get("inventoryKnown")
            or frame.get("paused")
        ):
            return
        life = frame.get("fittedLife")
        target_lap = future[0]["lap"] if future else frame["totalLaps"]
        short = life is not None and target_lap - frame["lap"] + 1 > max(1, life)
        if (
            forecast.get("acceptedAvailable") is False
            or short
            or (
                crossover
                and rows[0]["stops"][:1]
                == [{"lap": frame["lap"], "tyre": tactic["tyre"]}]
            )
        ):
            frame["autoUpdate"] = direction
            return
    same = [p for p in rows if p["stops"] == future]
    best = None
    if (
        "acceptedMs" in forecast
        and forecast.get("acceptedAvailable")
        and not frame.get("paused")
    ):
        best = compare_plans(frame, plan, future, rows)
    elif not frame.get("paused"):
        frame["attackUnavailable"] = (
            "수락한 일정에 의무 드라이 컴파운드 교체가 남음"
            if forecast.get("acceptedRuleMet") is False
            else "수락한 피트 일정과 사용 가능한 타이어로 완주 시간을 비교할 수 없음"
        )
    if best:
        call, pick = best
        if direction:
            frame["autoUpdate"] = direction
        if pick["id"] in ("Stay", "Box", "Extend"):
            # Publish the winning complete schedule where it can actually be accepted.
            index = next(
                (i for i, p in enumerate(forecast["plans"]) if p["id"] == "B"), None
            )
            if index is None:
                raise ValueError("No live plan slot for attack")
            pick = {**pick, "id": "B"}
            forecast["plans"][index] = pick
            frame["attackComparison"]["attackId"] = "B"
        forecast["recommended"] = pick["id"]
        frame["strategyCall"] = call
    else:
        forecast["recommended"] = next(
            (p["id"] for p in same if p["id"] == frame.get("selectedPlan")),
            same[0]["id"] if same else None,
        )
        frame["strategyCall"] = None
    frame["holdingPlan"] = best is None


def compare_plans(frame, plan, future, rows):
    forecast = frame["forecast"]
    profile = frame.get("strategyError") or {}
    errors = (
        profile.get("paceMs"),
        profile.get("exitMs"),
        profile.get("paceTail"),
        profile.get("exitTail"),
    )
    measured = None if None in errors else errors
    hold = {(max(frame["lap"], s["lap"]), s["tyre"]) for s in future}
    options = {}
    inputs = []
    responses = {}
    schedules = set()
    fitted = frame["cars"][frame["player"]].get("tyre")
    extras = () if frame.get("activeDirection") else forecast.get("attackOptions", ())
    for row in [*rows, *extras]:
        stops = frozenset((s["lap"], s["tyre"]) for s in row["stops"])
        if (
            stops == hold
            or stops in schedules
            or row.get("tyreIssues")
            or row.get("lifeShortfall")
            or (
                forecast.get("compoundChangeRequired", not forecast.get("serviced"))
                and not any(tyre != fitted or tyre in ("I", "W") for _, tyre in stops)
            )
            or not forecast.get("inventoryKnown")
        ):
            continue
        # A moved stop introduces one changed pit outcome, not two.
        changes = max(len(hold - stops), len(stops - hold))
        schedules.add(stops)
        inputs.append((row["id"], row["attackMs"], changes))
        responses[row["id"]] = row["responseRanksAtMs"]
        options[row["id"]] = row
    result = f125_core.compare_attack(
        forecast["acceptedMs"], forecast["rankBoundaries"], inputs, measured, responses
    )
    frame["attackComparison"] = result
    pick = options.get(result.get("attackId"))
    if not pick:
        return None
    result["attackStops"] = pick["stops"]
    result["acceptedStops"] = future
    result["overdue"] = bool(future and future[0]["lap"] < frame["lap"])
    late = forecast.get("lateStint")
    if (
        late
        and not future
        and late["action"] == "stay"
        and pick["stops"] == [{"lap": frame["lap"], "tyre": late["tyre"]}]
        and late["stayFinish"] < late["boxFinish"]
    ):
        result["change"] = False
        result["lateDefence"] = True
    if not result["change"] or frame.get("paused"):
        return None
    basis = plan.evidence or {}
    now = observed(frame)
    reason = changed_evidence(basis, now)
    if reason is None:
        return None
    first = next(iter(pick["stops"]), None)
    at = first["lap"] if first else frame["totalLaps"]
    tyre = first["tyre"] if first else now["tyre"]
    action = "box" if first and at == frame["lap"] else "stay"
    instruction = f"Box on lap {at} for {tyre}." if first else "Stay out to the flag."
    hold_rank = result["holdRanks"][2]
    attack_rank = result["attackRanks"][2]
    tactic = forecast.get("tactic") or {}
    kind = (
        tactic.get("kind")
        if tactic.get("strong") and (at, tyre) == (tactic.get("at"), tactic.get("tyre"))
        else "position_attack"
    )
    speech = (
        f"{instruction} Holding projects P{hold_rank}, attacking P{attack_rank}. "
        f"Across scenarios we could gain {result['upside']} or lose {result['downside']} places. "
        f"Projected gain {result['gainMs'] / 1000:.1f} seconds against a {result['thresholdMs'] / 1000:.1f} second error threshold."
    )
    return (
        {
            "kind": kind,
            "strong": True,
            "action": action,
            "tyre": tyre,
            "at": at,
            "speech": speech,
            "target": tactic.get("target", "") if kind != "position_attack" else "",
            "evidence": reason,
            "acceptanceKey": str((basis.get("lap"), plan.stops)),
            "eventKey": str(
                (kind, tyre, reason, now["surface"], now["flag"], len(pick["stops"]))
            ),
        },
        pick,
    )


def changed_evidence(old, new):
    if not old or "field" not in old:
        return None
    if new["surface"] != old["surface"]:
        return "surface_changed"
    if new["flag"] != old["flag"]:
        return "flag_changed"
    if (
        new["lifeEnd"] is not None
        and old.get("lifeEnd") is not None
        and new["lifeEnd"] < old["lifeEnd"]
    ):
        return "tyre_life_shortfall"
    if (
        new["lap"] > old["lap"]
        and new["timedLap"]
        and new["timedLap"] != old.get("timedLap")
    ):
        return "new_lap_pace"
    for code, before in old["field"].items():
        after = new["field"].get(code)
        if after and (
            (before[0] is not None and after[0] is not None and after[0] > before[0])
            or (not before[2] and after[2])
        ):
            return "opponent_stop"
    if new["position"] != old["position"]:
        return "position_changed"
    if any(
        after
        and before[3] is not None
        and after[3] is not None
        and abs(before[3] - after[3]) >= 1000
        for code, before in old["field"].items()
        if (after := new["field"].get(code))
    ):
        return "opponent_gap_changed"
    return None
