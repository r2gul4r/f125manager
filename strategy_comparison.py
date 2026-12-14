"""Compare the cost of the difference between two executable schedules."""

from math import ceil, hypot, sqrt

import f125_core


def key(row):
    return tuple((s["lap"], s["tyre"]) for s in row["stops"])


def distinct(rows):
    """Count each physical path once, even when two labels share it."""
    paths = {}
    for row in rows:
        paths.setdefault(key(row), row)
    return list(paths.values())


def exposure(first, other, end):
    """Count changed compound-laps and age offsets on the same compound.

    After a one-lap shift to the same compound, most of the underlying
    pace is shared. Count the age difference relative to the older set.
    """
    before = dict(first)
    after = dict(other)
    different = 0
    age = 0.0
    a = b = (0, None)
    for n in range(min([*before, *after, end]) + 1, end + 1):
        if n - 1 in before:
            a = (n - 1, before[n - 1])
        if n - 1 in after:
            b = (n - 1, after[n - 1])
        if a[1] != b[1]:
            different += 1
        elif a[0] != b[0]:
            age += abs(a[0] - b[0]) / max(1, n - min(a[0], b[0]))
    return different, age


def margin(errors, hold, plan, end, neutral=False):
    extra = abs(len(hold) - len(plan))
    if neutral and not extra and hold and plan and hold[0][0] != plan[0][0]:
        extra = 1
    pace, exit_ms, tail, exit_tail = (
        errors.get(k) for k in ("paceMs", "exitMs", "paceTail", "exitTail")
    )
    if (
        pace is None
        or tail is None
        or (extra and (exit_ms is None or exit_tail is None))
    ):
        return None
    changed, age = exposure(hold, plan, end)
    # Keep the full measured horizon when no single-lap data is available.
    # Independent residuals are a working assumption, not a confidence level.
    if errors.get("unitPaceMs") is not None and errors.get("unitTailMs") is not None:
        pace = errors["unitPaceMs"] * sqrt(max(1, changed + age))
        tail = errors["unitTailMs"] * sqrt(max(1, changed + age))
    margin_ms = ceil(hypot(pace, (exit_ms or 0) * extra))
    tail_ms = max(margin_ms, ceil(hypot(tail, (exit_tail or 0) * extra)))
    return (margin_ms, tail_ms, changed, round(age, 2), extra)


def delay_exposure(forecast, hold, candidate, incumbent=None):
    """Residual cost of a worse rejoin after running BOTH paths in traffic.

    Trials are aligned by the source visit. A confirmed occupied box applies
    only now. Missing prices (e.g. a crossover) must never look like zero risk.
    """
    context = forecast.get("delayContext")
    if not context:
        return None
    queue, samples = context
    size = max(1, samples)
    clear = [(0, 0, 0)] * size
    before = (
        (
            incumbent.get("serviceDelays")
            if incumbent is not None
            else forecast.get("acceptedDelays")
        )
        if hold
        else clear
    )
    after = candidate.get("serviceDelays") if candidate["stops"] else clear
    if not before or not after or len(before) != size or len(after) != size:
        return None
    # Each row = extra lane time, places lost at the merge, additional
    # race time after re-passing. This already subtracts ordinary traffic.
    left = sum(r[1] for r in before)
    right = sum(r[1] for r in after)
    residual = sum(b[2] - a[2] for a, b in zip(before, after, strict=True))
    # No positive credit for gambling on a delay. Do not penalise a shift
    # for a shared service if the lost positions are fully recoverable.
    extra_queue = queue and any(b[0] > a[0] for a, b in zip(before, after, strict=True))
    guard = max(0, ceil(residual / size)) if right > left or extra_queue else 0
    return {
        "samples": samples,
        "queueMs": queue,
        "holdLoss": round(left / size, 4),
        "attackLoss": round(right / size, 4),
        "guardMs": guard,
    }


REACTIONS = ("planned", "frontCover", "rearCover", "bothCover", "extend", "stayOut")


def reaction_check(forecast, hold, candidate, incumbent=None):
    """Pair complete schedules at the same pace. Never treat six cases as votes."""
    left = (
        incumbent.get("reactions")
        if incumbent is not None
        else forecast.get("acceptedReactions")
    )
    right = candidate.get("reactions")
    if not left or not right:
        return None
    drivers = forecast.get("reactionDrivers") or {}
    actors = [
        drivers.get(plan[0]["lap"], []) if plan else []
        for plan in (hold, candidate["stops"])
    ]
    if not any(actors):
        return None
    swings = [a - b for a, b in zip(left[0], right[0], strict=True)]
    active = [
        i for i in range(1, len(REACTIONS))
        if any(p[i] != p[0] for side in actors for _, _, p in side)
    ]
    if not active:
        return None
    # Preserve the previous stress verdict for older snapshots. In the
    # probabilistic policy the complete paths are already in the field CDF.
    upside, downside = max(0, max(swings)), max(0, -min(swings))
    erased = swings[0] > 0 and all(swings[i] <= 0 for i in active)
    return {
        "cases": REACTIONS,
        "holdDrivers": actors[0],
        "attackDrivers": actors[1],
        "holdRanks": left[0],
        "attackRanks": right[0],
        "holdTrafficDeltaMs": left[1],
        "attackTrafficDeltaMs": right[1],
        "places": swings,
        "blocked": not forecast.get("rankModel") and (downside > upside or erased),
        "stressOnly": bool(forecast.get("rankModel")),
        "reason": "loss_exceeds_gain" if downside > upside else "gain_erased" if erased else None,
    }


def expected_order(row):
    """Minimise expected position, favouring fewer services on a true tie."""
    ev = row["expectation"]
    return round(ev["rank"], 10), len(row["stops"]), ev["timeMs"], key(row)


def expected_comparisons(fc, before, options):
    """Score all paths against one draw of the field per case, in Rust."""
    scores = f125_core.score_rank_options(
        fc["_rankCases"], before,
        [(row["_finishTimes"], error) for row, error in options],
        (fc.get("rankModel") or {}).get("pairedDraws"),
    )
    for score in scores:
        score["samplingGuard"] = sampling_guard(score)
    return scores


def sampling_guard(score):
    # Comparing many paths exposes the maximum to simulation noise. Two
    # paired standard errors give a stability margin that shrinks with
    # better resolution. This is not a confidence level for real races.
    # An explicit probability table has no Monte Carlo uncertainty.
    return 2 * score["samplingResolution"]


def clears_error(score, *, neutral_without_margin=False):
    # Charge the clock error in each draw, then compare net positions to
    # numerical uncertainty. Only a live neutralisation can lack a clock margin.
    net = score["gainAfterError"]
    if net is None and neutral_without_margin:
        net = score["gain"]
    return (net is not None and score["gain"] > 1e-9
            and net > sampling_guard(score) + 1e-9)


def neutral_choice(frame, options, waits, rejected):
    """A live SC/VSC window can be priced even with no historical margin.

    Require a gain over the incumbent and check that a one-lap extension
    of the neutralisation would not give a better expected waiting plan.
    Do not fabricate a restart probability or debit observed delays twice.
    """
    fc = frame["forecast"]
    errors = frame.get("strategyError") or {}
    now = [r for r in options if r["stops"][0]["lap"] == frame["lap"]]
    if not now:
        return None
    incumbent = waits[0][4]
    before = incumbent["_finishTimes"] if incumbent else fc.get("_holdTimes")
    if not before:
        return None
    error = None
    if (errors.get("exitScope") != "service-scenario" and
            all(errors.get(k) is not None for k in ("paceMs", "exitMs", "paceTail", "exitTail"))):
        error = max(errors["paceMs"], errors["exitMs"])
    pairs = [(r, error) for r in now]
    scores = expected_comparisons(fc, before, pairs)
    for time, _, _, _, wait in waits[1:]:
        discount = wait["remainingMs"] - time
        later = [ms - discount for ms in wait["_finishTimes"]]
        for score, check in zip(scores, expected_comparisons(fc, later, pairs), strict=True):
            score["continuedNeutralGain"] = min(score.get("continuedNeutralGain", float("inf")),
                                                  check["gain"])
    valid = []
    for row, score in zip(now, scores, strict=True):
        if (clears_error(score, neutral_without_margin=error is None)
                and score.get("continuedNeutralGain", 0) >= -1e-9):
            valid.append((row, score))
        elif rejected is not None:
            rejected.add(key(row))
    if not valid:
        return None
    row, score = min(valid, key=lambda x: expected_order(x[0]))
    frame["decisionComparison"] = {
        "change": True, "attackId": row["id"], "holdStops": waits[0][3],
        "attackStops": row["stops"], "rankModel": fc["rankModel"], "expected": score,
        "thresholdMs": error, "gainMs": score["timeGainMs"],
        "holdRanks": waits[0][1], "attackRanks": row["scenarioRanks"],
        "evaluatedOptions": len(now), "bestEligibleGain": max(s["gain"] for _, s in valid),
    }
    return row


def compare(
    frame, rows, hold, hold_ms, bounds, reference_ms=None, *, incumbent=None, display_audit=None
):
    baseline = key({"stops": hold})
    errors = frame.get("strategyError") or {}
    options = []
    responses = {}
    costs = {}
    prices = {}
    references = {}
    exposures = {}
    debits = {}
    forecast = frame.get("forecast") or {}
    before = (incumbent.get("_finishTimes") if incumbent is not None
              else forecast.get("_holdTimes"))
    weighted = "_rankCases" in forecast
    seen = {baseline}
    for row in rows:
        path = key(row)
        if path in seen:
            continue
        seen.add(path)
        if row.get("responseRanksAtMs") is None or (
            weighted and (not before or not row.get("_finishTimes"))
        ):
            continue
        id_ = row["id"]
        price = margin(
            errors,
            baseline,
            path,
            frame["totalLaps"],
            frame.get("flag") in ("SC", "VSC"),
        )
        if (
            price is not None
            and len(path) > len(baseline)
            and reference_ms is not None
            and row.get("referenceMs") is not None
        ):
            # An extra stop must pay back both with the game's per-set
            # deltas and with compound pace only, in unobstructed air.
            free_gain = reference_ms - row["referenceMs"]
            references[id_] = free_gain
            discrepancy = max(0, hold_ms - row["remainingMs"] - free_gain)
            price = (price[0] + discrepancy, price[1] + discrepancy, *price[2:])
        risk = delay_exposure(forecast, hold, row, incumbent)
        if risk:
            exposures[id_] = risk
            # A delay can only cost time. Increasing the symmetric error
            # would also make the optimistic responses *faster*. Unshared
            # stops already pay a measured exit margin, so use the larger
            # of the two bounds rather than charging for it twice.
            debit = 0
            if price is not None and not weighted:
                covered = price[0] if price[4] else 0
                debit = max(0, risk["guardMs"] - covered)
            risk["appliedMs"] = debit
            if debit:
                debits[id_] = debit
        prices[id_] = price
        if price is not None:
            costs[id_] = price[:2]
        options.append((id_, row["remainingMs"], max(0, len(path) - len(baseline))))
        responses[id_] = row["responseRanksAtMs"]
    charged = (
        [(id_, ms + debits.get(id_, 0), extra) for id_, ms, extra in options]
        if debits
        else options
    )
    choices = {r["id"]: r for r in rows}
    scores = {}
    if weighted and options:
        pairs = [
            (choices[name], costs[name][0] if name in costs else None)
            for name, _, _ in options
        ]
        scores = dict(zip(
            (name for name, _, _ in options),
            expected_comparisons(forecast, before, pairs), strict=True,
        ))

    def select(candidates):
        if scores and candidates:
            eligible = [c for c in candidates if clears_error(scores[c[0]])]
            best = min(eligible or candidates, key=lambda c: expected_order(choices[c[0]]))
            name = best[0]
            # Keep the five older sensitivity columns for diagnostics only.
            # Never count them as independent observations in the policy.
            response = f125_core.compare_attack(hold_ms, bounds, [best], None, responses, costs)
            score = scores[name]
            response.update(
                expected=score, rankModel=forecast["rankModel"], change=bool(eligible),
                evaluatedOptions=len(candidates), aboveErrorOptions=len(eligible),
                gainMs=score["timeGainMs"],
                fastestGainMs=max(scores[c[0]]["timeGainMs"] for c in candidates),
                bestEligibleGain=max((scores[c[0]]["gain"] for c in eligible), default=None),
            )
            if check := reaction_check(forecast, hold, choices[name], incumbent):
                response["rivalResponses"] = check
            return response
        excluded = []
        while True:
            response = f125_core.compare_attack(hold_ms, bounds, candidates, None, responses, costs)
            leader = choices.get(response.get("attackId"))
            check = reaction_check(forecast, hold, leader, incumbent) if leader else None
            if check:
                response["rivalResponses"] = check
            if not (response.get("change") and check and check["blocked"]):
                if excluded:
                    response["responseRejected"] = excluded
                    response["evaluatedOptions"] = len(options)
                return response
            excluded.append({"id": leader["id"], "stops": leader["stops"], **check})
            # Re-price the remaining paths so a robust runner-up can win.
            candidates = [c for c in candidates if c[0] != leader["id"]]
            if not candidates:
                response.update(change=False, responseRejected=excluded, evaluatedOptions=len(options))
                return response

    result = select(charged)
    row = next((r for r in rows if r["id"] == result.get("attackId")), None)
    if display_audit is not None:
        # A subset can only change the
        # decision if the accepted winner is absent. Reuse its costs and
        # reaction inputs; the audit must have no effect on the live call.
        labels = ("A", "B", "C", "Base")
        shown = [c for c in charged if c[0] in labels]
        expanded = row["stops"] if result.get("change") and row else hold
        restricted = expanded
        if result.get("change") and row and row["id"] not in labels:
            visible = select(shown) if shown else {}
            restricted = choices[visible["attackId"]]["stops"] if visible.get("change") else hold
        display_audit.update(
            expanded=expanded, restricted=restricted, different=expanded != restricted,
            expandedCount=len(charged), restrictedCount=len(shown),
        )
    result["pricedOptions"] = len(costs)
    if exposures:
        result["delayOptions"] = len(exposures)
        result["exposedOptions"] = sum(bool(r["guardMs"]) for r in exposures.values())
    if debits:
        without = select(options)
        result["withoutDelay"] = {
            k: without.get(k) for k in ("attackId", "change", "thresholdMs")
        }
    if row:
        debit = debits.get(row["id"], 0)
        if debit:
            # Preserve gross plan savings and report the all-in hurdle for
            # the cover / overcut checks. Ranks already include the debit.
            result["gainMs"] += debit
            result["thresholdMs"] += debit
        if row["id"] in exposures:
            result["delayRisk"] = exposures[row["id"]]
        result["attackStops"] = row["stops"]
        result["holdStops"] = hold
        price = prices[row["id"]]
        if price:
            result.update(
                changedLaps=price[2],
                ageExposure=price[3],
                unsharedStops=price[4],
                tailMs=price[1] + debit,
            )
        result["traffic"] = row.get("rejoinTraffic")
        result["extraServiceReferenceGainMs"] = references.get(row["id"])
        if scores:
            result["expected"]["hold"] = (incumbent.get("expectation") if incumbent is not None
                                          else forecast.get("acceptedExpectation"))
            result["expected"]["attack"] = row["expectation"]
    return result, row
