"""Observed rival pit responses, priced on the same candidates as the incumbent."""

import strategy_comparison


def review_signal(frame, call):
    """One review when an observed rival drops out of the local order."""
    name = call.get("target")
    if not name or not any(
        row[0] == frame["lap"] for row in (call.get("comparisons") or ())
    ):
        return None
    # A price or scenario change alone cannot force another evaluation.
    target = unique_target(frame, name)
    if not target or not (target.get("pit") or target.get("pitStops")):
        return None
    return name, target.get("pitStops"), bool(target.get("pit"))


def unique_target(frame, name):
    matches = [
        car
        for i, car in enumerate(frame["cars"])
        if i != frame["player"] and car.get("code") == name and not car.get("retired")
    ]
    return matches[0] if len(matches) == 1 else None


def observe(frame, basis):
    forecast = frame["forecast"]
    call = forecast.get("tactic") or {}
    name = call.get("target")
    gaps = call.get("comparisons")
    if (
        not name
        or not gaps
        or frame.get("flag") != "TRACK CLEAR"
        or forecast.get("weatherEvidence")
    ):
        return None
    target = unique_target(frame, name)
    if not target:
        return None
    previous = (basis.get("field") or {}).get(name)
    pit_count = target.get("pitStops")
    fresh_stop = bool(
        previous
        and previous[0] is not None
        and pit_count is not None
        and pit_count > previous[0]
    )
    lap = frame["lap"]
    # A prediction alone cannot fire this branch. Rust prices a confirmed
    # rival at the current lap, while future scenarios are strictly later.
    confirmed = next((row for row in gaps if row[0] == lap), None)
    observed = bool(confirmed and (target.get("pit") or fresh_stop))
    at, now, wait = confirmed or min(gaps, key=lambda row: row[0] or 256)
    kind = call.get("kind")
    return {
        "target": name,
        "rivalLap": at,
        "observed": observed,
        "boxGapMs": now,
        "waitGapMs": wait,
        "state": "hold" if observed else "watch",
        "kind": kind,
        "tyre": call.get("tyre")
        if call.get("strong")
        else (call.get("alternative") or (None, None))[1],
        "basis": "in_pit"
        if observed and target.get("pit")
        else "stop_recorded"
        if observed
        else "projection",
    }


def response(frame, rows, future):
    c = frame.get("conditionalPit")
    if not c or not c["observed"] or not future:
        return None
    fc = frame["forecast"]
    call = fc["tactic"]
    kind = c["kind"]
    lap = frame["lap"]
    if not call.get("strong") or kind not in ("cover", "overcut"):
        c["blocked"] = "no_cycle_advantage"
        return None
    at = lap + int(kind == "overcut")
    gap = (c["boxGapMs"] - c["waitGapMs"]) * (1 if at == lap else -1)
    if gap <= 0 or call.get("at") != at or (frame.get("pitApproach") or {}).get("late"):
        c["blocked"] = (
            "entry_closed"
            if (frame.get("pitApproach") or {}).get("late")
            else "no_cycle_advantage"
        )
        return None
    if (
        fc.get("acceptedMs") is None
        or not fc.get("acceptedAvailable")
        or fc.get("rankBoundaries") is None
    ):
        c["blocked"] = "no_price"
        return None
    first = {"lap": at, "tyre": c["tyre"]}
    if future[0] == first:
        c["blocked"] = "already_planned"
        return None
    # Only move the immediate stop. No extra visits or hidden changes to
    # later stints should ride along on a single opponent's pit signal.
    paths = [r for r in rows if r["stops"] == [first, *future[1:]]]
    if not paths:
        c["blocked"] = "no_legal_path"
        return None
    comparison, pick = strategy_comparison.compare(
        frame,
        paths,
        future,
        fc["acceptedMs"],
        fc["rankBoundaries"],
        fc.get("acceptedReferenceMs"),
    )
    margin = comparison.get("thresholdMs")
    c.update(thresholdMs=margin, gainMs=comparison.get("gainMs"))
    if (
        not comparison.get("change")
        or not pick
        or margin is None
        or gap <= margin
        or (not comparison.get("expected") and (
            comparison["clearedScenarios"] < 3 or comparison["downside"] > 0
        ))
    ):
        c["blocked"] = "insufficient_data" if margin is None else "inside_error_or_risk"
        return None
    c["state"] = "call"
    frame["decisionComparison"] = comparison
    return pick
