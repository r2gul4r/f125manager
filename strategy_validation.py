"""Lasting evidence for race validation. These checks are never strategy inputs."""

from functools import lru_cache
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from time import time_ns

import f125_core
from live_timing import COMPOUNDS, driver_codes
from practice_sim import player

# A reporting boundary for prolonged time at <= 2 km/h, not a cause or a cost.
HOLD_MS = 1500


@lru_cache(maxsize=1)
def model_id():
    """Bind a prospective test to the installed core and policy, even in a dirty tree."""
    root = Path(__file__).resolve().parent
    package = Path(f125_core.__file__).parent
    files = [*root.glob("*.py"), root / "data/strategy-errors-v1.csv"]
    files += list((root / "voice").glob("*.py"))
    files += [p for p in package.glob("f125_core*") if p.suffix in (".pyd", ".so")]
    digest = sha256(f125_core.__version__.encode())
    for file in sorted(files, key=lambda f: (f.parent.name, f.name)):
        if file.is_file():
            digest.update(file.name.encode())
            digest.update(sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def classify_visit(stop):
    """Report gross lane, timer, waiting and net loss separately. No imputation."""
    service = stop.get("serviceMs")
    lane = stop.get("auditLaneMs")
    holds = stop.get("auditHoldsMs")
    bounds = stop.get("routineBoundsMs")
    floor = stop.get("delayFloorMs")
    verified = stop.get("auditServiceVerified")
    # Do not invent a release delay when a telemetry stream drops out.
    before, after = holds or (None, None)
    moving = None
    if lane and service and verified and holds and lane >= service + sum(holds):
        moving = lane - service - sum(holds)
    delayed = bool(
        verified and bounds and floor and service and service >= bounds[1] + floor
    )
    waiting = bool(holds and max(holds) >= HOLD_MS)
    if not stop.get("exitMs") or not stop.get("actual"):
        reason = "incomplete"
    elif stop.get("penalty"):
        reason = "penalty"
    elif stop.get("wingRepair") or stop.get("repairs"):
        reason = "repair"
    elif stop.get("safetyChanged"):
        reason = "flag_change"
    elif (
        not verified
        or not bounds
        or not service
        or not floor
        or stop.get("tyreChanged") is not True
        or stop.get("repairs") is None
    ) or lane is not None and (lane < service or (holds and moving is None)):
        reason = "unknown"
    elif delayed:
        reason = "long_service_and_wait" if waiting else "long_service"
    elif waiting:
        reason = "extended_wait"
    elif not bounds[0] <= service <= bounds[1] or moving is None:
        reason = "unknown"
    else:
        reason = "routine"
    return {
        "class": reason,
        "laneMs": lane,
        "movingMs": moving,
        "serviceMs": service,
        "verified": bool(verified),
        "beforeMs": before,
        "afterMs": after,
        "boundsMs": bounds,
        "floorMs": floor,
        "holdThresholdMs": HOLD_MS,
        "safety": stop.get("safety"),
        "wet": stop.get("wet"),
        "entryMs": stop.get("entryMs"),
        "exitMs": stop.get("exitMs"),
        "modelDelayFlag": stop.get("serviceDelayed"),
    }


def outcome(raw):
    """One official player result and a complete set history, or no score."""
    me = player(raw)
    result = raw.get("finalClassification") or {}
    if (
        not me
        or raw.get("spectating")
        or result.get("status") != 3
        or result.get("slot") != me["slot"]
        or me.get("result") != 3
        or not 1 <= (result.get("position") or 0) <= 24
    ):
        return None
    stints = me.get("stints", ())
    if (
        not stints
        or len(stints) != me.get("pitStops", -1) + 1
        or stints[-1][0] != 255
        or any(c not in COMPOUNDS for _, c in stints)
        or any(not 0 <= end < nxt for (end, _), (nxt, _) in pairwise(stints))
    ):
        return None
    return {
        "rank": result["position"],
        "fitted": [c for _, c in stints],
        "stops": [
            {"lap": end + 1, "tyre": COMPOUNDS[c]}
            for (end, _), (_, c) in pairwise(stints)
        ],
    }


def path_status(row, result):
    """A diverging schedule has no factual finish error, even if it looks better."""
    if not result:
        return "no_result"
    if not row.get("held") or not row.get("auto"):
        return "not_active"
    if not row.get("available") or row.get("strategy") is None:
        return "not_available"
    n = sum(s["lap"] < row["lap"] for s in result["stops"])
    if (
        row.get("fitted") != result["fitted"][n]
        or row.get("visits", n) != n
        or row["strategy"] != result["stops"][n:]
    ):
        return "other_path"
    if not 1 <= (row.get("rank") or 0) <= 24:
        return "no_estimate"
    return "observed"


def pit_group(stops, visits):
    if not stops:
        return "no_more_stops"
    labels = set()
    for stop in stops:
        found = [p for p in visits if p["lap"] == stop["lap"]]
        labels.add(found[0]["class"] if len(found) == 1 else "unknown")
    return labels.pop() if len(labels) == 1 else "mixed"


def prediction(frame, raw, origin, elapsed=None):
    """Freeze the first offered price of a revision/lap while the player is on track."""
    me = player(raw)
    fc = frame.get("forecast") or {}
    if (
        not me
        or me.get("result") != 2
        or me.get("pit")
        or raw.get("paused")
        or raw.get("spectating")
        or raw.get("handoff")
        or frame.get("mode") != "race"
        or frame.get("raceFinished")
        or frame.get("pendingPitReview")
        or frame.get("awaitingStint")
        or not frame.get("holdingPlan")
        or frame.get("acceptedStops") is None
        or not fc.get("acceptedAvailable")
        or not frame.get("acceptedFinishPosition")
        or not frame.get("automaticStrategy")
        or frame.get("lap") != me.get("lap")
        or frame.get("session") != f"{raw['uid']}/{raw['epoch']}"
        or raw.get("timingFrame") is None
        or raw["timingFrame"] != frame.get("strategyTick")
    ):
        return None
    rivals = []
    if fc.get("rivals"):
        codes = driver_codes(raw["cars"])
        for car in raw["cars"]:
            forecast = fc["rivals"].get(codes[car["slot"]])
            if (
                not forecast
                or car["slot"] == me["slot"]
                or car.get("tyreDataPublic") is not True
                or car["result"] != 2
                or car["pit"]
                or not car["lap"]
                or not car.get("stints")
            ):
                continue
            rivals.append(
                {
                    "slot": car["slot"],
                    "lap": car["lap"],
                    "tyre": car.get("compound"),
                    "prior": [list(s) for s in car["stints"] if s[0] < 255],
                    "at": forecast.get("nextPitLap"),
                    "prob": forecast.get("probability"),
                    "count": forecast.get("expectedStops"),
                    "countProb": forecast.get("stopProbabilities"),
                }
            )
    return {
        "model": model_id(),
        "issuedMs": time_ns() // 1_000_000 if origin == "live" else None,
        "origin": origin,
        "recording": raw.get("recordingId"),
        "t": raw.get("timingMs") if elapsed is None else elapsed,
        "tick": raw["timingFrame"],
        "epoch": raw["epoch"],
        "lap": me["lap"],
        "pos": me.get("position"),
        "fitted": me.get("compound"),
        "visits": me.get("pitStops"),
        "rank": frame["acceptedFinishPosition"],
        "expectedRank": (fc.get("acceptedExpectation") or {}).get("rank"),
        "strategy": frame["acceptedStops"],
        "held": True,
        "auto": True,
        "available": True,
        "flag": frame.get("flag"),
        "weather": raw.get("weather"),
        "lossMs": frame.get("pitLossMs"),
        "rivals": rivals,
    }


def rival_outcome(row, car):
    """An unfinished race can confirm a stop, but cannot confirm no further stop."""
    stints = car.get("stints", ())
    n = len(row["prior"])
    if (
        not stints
        or n >= len(stints)
        or [list(s) for s in stints[:n]] != [list(s) for s in row["prior"]]
        or stints[n][1] != row["tyre"]
    ):
        return None
    visits = [end + 1 for end, _ in stints if end < 255]
    actual = visits[n] if n < len(visits) else None
    finished = (
        car["result"] == 3
        and car["pitStops"] == len(visits)
        and not car["pit"]
        and stints[-1][0] == 255
    )
    if actual is None and not finished:
        return None
    if actual is not None and (
        len(stints) <= n + 1 or not row["lap"] <= actual <= car["lap"]
    ):
        return None
    return {"actual": actual, "total": len(visits) if finished else None}


def review_prices(prices, raw, visits):
    """Only saved predictions can earn an error. Keep unobserved choices visible."""
    result = outcome(raw)
    recording = raw.get("recordingId")
    checks = []
    cars = {c["slot"]: c for c in raw["cars"]}
    seen = set()
    for row in sorted(prices, key=lambda p: (p.get("t") or 0, p["revision"])):
        if recording and recording != row.get("recording"):
            continue
        # Branch pruning belongs to the journal. Never attach later timestamps
        # from an open database to an older recording of the same UID.
        if row.get("tick") is None or row["tick"] > raw.get("timingFrame", -1):
            continue
        status = path_status(row, result)
        group = None
        if status == "observed":
            if any(
                s["lap"] == p["lap"]
                and p.get("entryMs") is not None
                and (row.get("t") is None or row["t"] >= p["entryMs"])
                for p in visits
                for s in row["strategy"]
            ):
                status = "late"
            else:
                group = pit_group(row["strategy"], visits)
        timings = []
        for forecast in row["rivals"]:
            key = forecast["slot"], forecast["lap"]
            if key in seen:
                continue
            seen.add(key)
            label = rival_outcome(forecast, cars.get(forecast["slot"], {}))
            if label is not None:
                timings.append({**forecast, **label})
        checks.append(
            {
                **{
                    k: row[k]
                    for k in (
                        "origin",
                        "model",
                        "issuedMs",
                        "revision",
                        "lap",
                        "tick",
                        "t",
                        "flag",
                        "rank",
                        "strategy",
                    )
                },
                "expectedRank": row.get("expectedRank"),
                "status": status,
                "pitGroup": group,
                "rivals": timings,
                "finishError": result["rank"] - row["rank"]
                if status == "observed"
                else None,
            }
        )
    return checks
