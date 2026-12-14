"""Adapt one native UDP snapshot to the dashboard contract. No fixture data is used."""
from collections import Counter
from itertools import pairwise
from math import ceil
from statistics import median
from typing import NamedTuple
from unicodedata import normalize

import exit_forecast
import f125_core
from fuel_strategy import fuel_estimate
from strategy_calls import (
    apply_strategy,
    remaining_stops,
    service_pending,
    usable_direction,
)
from strategy_error import error_profile, p75
from strategy_observations import atypical_laps, battle_cost

COMPOUNDS = {16: "S", 17: "M", 18: "H", 7: "I", 8: "W"}
RAIN = ("Clear", "Light cloud", "Overcast", "Light rain", "Heavy rain", "Storm")
SESSION = ("Unknown", "FP1", "FP2", "FP3", "Practice", "Q1", "Q2", "Q3", "Qualifying",
           "One-shot qualifying", "SQ1", "SQ2", "SQ3", "Sprint qualifying", "Sprint qualifying",
           "Race", "Race 2", "Race 3", "Time Trial", "Sprint", "Sprint")
EVENTS = {"FLBK":"플래시백", "FTLP":"최고 랩", "RTMT":"리타이어", "RDFL":"레드 플래그",
          "OVTK":"추월", "SCAR":"세이프티카 상태 변경", "PENA":"페널티", "RCWN":"레이스 우승",
          "LGOT":"레이스 시작", "SEND":"세션 종료", "SSTA":"세션 시작", "COLL":"차량 접촉",
          "DTSV":"드라이브스루 이행", "SGSV":"스톱 앤 고 이행"}

# EA event packet, penaltyType and infringementType appendices (2025/2026).
PENALTIES = (
    "드라이브스루", "스톱 앤 고", "그리드 강등", "페널티 이행 알림", "시간 페널티", "경고", "실격",
    "포메이션 랩 제외", "장시간 정차 경고", "타이어 규정 위반", "현재 랩 무효", "현재·다음 랩 무효",
    "현재 랩 무효", "현재·다음 랩 무효", "현재·이전 랩 무효", "현재·이전 랩 무효", "리타이어", "흑기 경고",
)
INFRINGEMENTS = (
    "저속 주행 방해", "역주행 방해", "출발선 후진", "큰 충돌", "경미한 충돌", "충돌 후 순위 미반환",
    "충돌 후 여러 순위 미반환", "코너 절단으로 시간 이득", "코너 절단 추월", "코너 절단 다중 추월",
    "피트 출구 경계선 침범", "청기 무시", "황기 무시", "드라이브스루 미이행", "드라이브스루 누적",
    "드라이브스루 이행 기한 임박", "이번 랩 드라이브스루 이행", "피트레인 과속", "장시간 정차",
    "타이어 규정 미준수", "페널티 누적", "반복 경고", "실격 임박", "지정 타이어 선택", "지정 타이어 선택",
    "코너 절단", "트랙 이탈", "트랙 이탈로 소폭 시간 이득", "트랙 이탈로 시간 이득", "트랙 이탈로 큰 시간 이득",
    "벽 접촉 주행", "플래시백 사용", "트랙으로 리셋", "피트레인 방해", "부정 출발", "세이프티카 상황 충돌",
    "세이프티카 상황 추월", "세이프티카 속도 위반", "VSC 속도 위반", "포메이션 랩 저속 주행",
    "포메이션 랩 정차", "기계 고장", "차량 파손", "세이프티카 대열 이탈", "흑기 제한 시간",
    "스톱 앤 고 미이행", "드라이브스루 미이행", "엔진 부품 교체", "기어박스 교체", "파르크 페르메 위반",
    "리그 그리드 강등", "재시도", "부당한 시간 이득", "의무 피트스톱", "속성 부여",
)


def race_events(raw, codes, session):
    result = []
    slots = 24 if raw["format"] == 2026 else 22

    def driver(slot):
        return codes.get(slot, f"#{slot + 1}") if 0 <= slot < slots else ""

    log = raw.get("eventLog")
    entries = ((f"{raw['uid']}/{epoch}", event) for epoch, event in log) if log is not None else (
        (session, event) for event in raw["events"])
    for event_session, (frame, kind, slot, lap, *extra) in entries:
        if kind not in EVENTS:
            continue
        data = bytes(extra[0]) if extra else b""
        name = driver(slot) if kind in ("FTLP", "RTMT", "RCWN", "DTSV", "SGSV", "COLL", "OVTK") else ""
        label, detail = EVENTS[kind], ""
        if kind == "PENA" and data:
            penalty, reason, slot, other, seconds, _, _ = data
            name = driver(slot) or "선수 미상"
            label = PENALTIES[penalty] if penalty < len(PENALTIES) else f"페널티 #{penalty}"
            if seconds and penalty in (1, 4):
                label += f" {seconds}초"
            if penalty not in (12, 13, 15):
                detail = INFRINGEMENTS[reason] if reason < len(INFRINGEMENTS) else f"사유 코드 {reason}"
                if reason in (3, 4, 5, 6, 8, 9, 35, 36) and other != slot and driver(other):
                    detail += f" · 상대 {driver(other)}"
        elif kind in ("OVTK", "COLL") and data:
            rival = driver(data[0])
            detail = f"상대 {rival}" if rival else ""
        result.append({"id": f"{event_session}:{frame}:{kind}:{slot}:{data.hex()}", "lap": lap,
                       "driver": name, "label": label, "detail": detail})
    return result


def connection_state(raw):
    if raw.get("handoff"):
        return "Last recording"
    if raw.get("error"):
        return "UDP error"
    age = raw["ageMs"]
    if age is None:
        return "Waiting for UDP" if not raw["accepted"] else "Waiting for timing"
    if raw.get("paused") and raw.get("cars"):
        return "Paused"
    if age > 10000:
        return "UDP disconnected"
    if age > 2000:
        return "Stale data"
    return "Live" if raw.get("cars") else "Waiting for timing"


def driver_codes(rows):
    codes = {}
    for row in rows:
        words = normalize("NFKD",row["name"]).encode("ascii","ignore").decode().strip().split()
        codes[row["slot"]] = words[-1][:3].upper() if words else ""
    counts = Counter(codes.values())
    return {slot: code if code and counts[code] == 1 and not code.startswith("#") else f"#{slot+1}"
            for slot, code in codes.items()}


def car_row(raw, c, code):
    history = c.get("history", [])
    completed = [(n, ms, sectors, valid) for n, (ms, sectors, valid) in enumerate(history, 1)
                 if ms and n < c["lap"]]
    last, last_valid = next(((sectors, valid) for n, _, sectors, valid in reversed(completed)
                             if n == c["lap"]-1), ([0]*3, 0))
    previous = 0
    stints = []
    for end, compound in c.get("stints", []):
        last_lap = max(0, c["lap"]-1) if end == 255 else end
        if last_lap < previous or last_lap >= max(c["lap"], 1):
            break
        stints.append({"tyre": COMPOUNDS.get(compound), "laps": last_lap-previous})
        previous = last_lap
    tyre, age = current_tyre(c)
    if tyre and age is not None and (not stints or stints[-1]["tyre"] != tyre):
        stints.append({"tyre": tyre, "laps": age})
    elif tyre and stints and age is not None:
        stints[-1]["laps"] = age
    distance = c["distance"]
    mini_progress = None
    if raw.get("sectorStarts") and distance is not None:
        bounds = [0, *raw["sectorStarts"], raw["length"]]
        mini_progress = [max(0, min(8, int(8*(distance-a)/(b-a)))) for a,b in pairwise(bounds)]
    penalties, drive_through, stop_go = c.get("penalties", (0,0,0))
    show_finish = (c["lap"] > 1 and 0 <= c.get("currentMs", 5000) < 5000
                   and not c["pit"] and c["result"] == 2 and not any(c["splits"]))
    s3 = last[2] if show_finish else 0
    return {"code": code, "color": "#" + bytes(c.get("rgb", (135,135,135))).hex().upper(),
            "world": c.get("world"), "position": c["position"], "timingLap":c["lap"], "pitStops":c.get("pitStops"),
            "change": c["grid"]-c["position"] if c["grid"] else None,
            "gapMs": c.get("raceGapMs",c["gapMs"]), "intervalMs": c["intervalMs"] if c.get("intervalValid", True) else None, "lastMs": c["lastMs"],
            "bestMs": min((ms for _, ms, _, valid in completed if valid & 1), default=0),
            "sectors": last, "personal": [min((sec[i] for _, _, sec, v in completed
                                               if sec[i] and v & (2 << i)), default=0) for i in range(3)],
            "liveSectors": [*c["splits"],s3], "miniProgress": mini_progress, "minis": c.get("minis", []),
            "miniLastLap": c.get("miniLastLap",False),
            "sectorEligible": [not c.get("invalid"), not c.get("invalid"), bool(last_valid & 8)],
            "pendingPenalties": ([{"kind":"time","seconds":penalties}] if penalties else [])
                + [{"kind":"drive_through","seconds":0}]*min(drive_through,1)
                + [{"kind":"stop_go","seconds":0}]*min(stop_go,1),
            "wheelWear": c.get("wheelWear"), "tyre": tyre, "age": age if tyre else None, "stintAge": age is not None and c.get("age") is None,
            "stints": stints, "speed": c.get("speed"), "pit": c["pit"], "retired": c["result"] in (4,5,6,7),
            "phase": (distance / raw["length"]) % 1 if distance is not None and raw["length"] else None}


def colour_sectors(cars):
    best = [None, None, None]
    for car in cars:
        times = car["liveSectors"]
        for i, ms in enumerate(times):
            for candidate in (car["personal"][i], ms if car["sectorEligible"][i] else 0):
                if candidate and (best[i] is None or candidate < best[i]):
                    best[i] = candidate
    for car in cars:
        eligible = car.pop("sectorEligible")
        car["sectorStatus"] = []
        for i, ms in enumerate(car["liveSectors"]):
            status = "pending"
            if ms and eligible[i]:
                if ms == best[i]:
                    status = "fastest"
                elif not car["personal"][i] or ms <= car["personal"][i]:
                    status = "personal"
                else:
                    status = "normal"
            car["sectorStatus"].append(status)


def battle_gap(leader, follower):
    gap = follower["intervalMs"]
    if not gap or not follower.get("intervalValid", True) or any(c["pit"] or c["result"] != 2 for c in (leader, follower)):
        return None
    fg, lg = (c.get("raceGapMs",c["gapMs"]) for c in (follower,leader))
    if fg is None or lg is None:
        return None
    leader_gap = max(0, fg-lg)
    if abs(gap-leader_gap) > max(2000, leader_gap/5):
        return None
    return gap


def live_pace(leader, follower, trend, raw):
    gap = battle_gap(leader,follower)
    if gap is None:
        return None
    # The player crosses the timing line inside the lane on some circuits.
    # Both the entry and exit lap may include service time.
    def clean_last(car):
        if car["lap"] < 2 or car["lap"]-1 in pit_laps(raw,car):
            return 0
        if car.get("age") in (0, 1) and car.get("stints") and len(car["stints"]) > 1:
            return 0
        history = car.get("history", [])
        if len(history) >= car["lap"]-1 and not history[car["lap"]-2][2] & 1:
            return 0
        return car["lastMs"]
    leading, following = clean_last(leader), clean_last(follower)
    window = None
    partial = False
    if trend and tuple(trend[:2]) == (leader["slot"], follower["slot"]):
        reference = 0
        for car, last in ((follower,following),(leader,leading)):
            reference,partial = running_pace(dict(car,lastMs=last),raw.get("length",0),pit_laps(raw,car),
                                             raw.get("sectorStarts"))
            if reference:
                break
        if not reference:
            timed = [c["lastMs"] for c in raw.get("cars", []) if c["result"] == 2 and c["lap"] > 1
                     and not c["pit"] and (c.get("age") or 0) > 1 and c["lastMs"] > 0]
            reference = int(median(timed)) if timed else 0
        result = f125_core.battle_projection(gap, trend[2], reference)
        window = trend[3]
    elif leader["lap"] == follower["lap"]:
        estimates = [running_pace(c,raw.get("length",0),pit_laps(raw,c),raw.get("sectorStarts"))
                     for c in (leader,follower)]
        partial = all(part for _,part in estimates) and (
            all(c.get("history") for c in (leader,follower)) or
            abs((leader.get("distance") or 0)-(follower.get("distance") or 0)) <= .05*raw.get("length",0))
        result = (f125_core.closing_pace(gap, estimates[0][0], estimates[1][0]) if partial
                  else f125_core.closing_pace(gap, leading, following))
    else:
        return None
    if result is None:
        return None
    return {"deltaMs": result[0], "laps": result[1], "gapMs":gap, "windowMs":window,
            "partialLap":partial, "lap":follower["lap"] if window or partial else leader["lap"]-1,
            "leader": leader["code"], "follower": follower["code"]}


def displayed_battle(leader, follower, average):
    gap = battle_gap(leader,follower)
    if gap is None:
        return None
    known = average and tuple(average[:2]) == (leader["slot"],follower["slot"])
    eta = None
    if gap <= 1000:
        eta = 0
    elif known and average[3] > 0:
        eta = max(1,average[4] or 0)
    return {"leader":leader["code"],"follower":follower["code"],"gapMs":gap,
            "deltaMs":average[3] if known else 0,
            "laps":eta,
            "lap":average[2] if known else follower["lap"], "sampleLaps":average[5] if known else 0}


def running_pace(car, length, pit_laps=(), sector_starts=None):
    """Estimate lap duration from elapsed game time and share of lap completed."""
    ms, projected, _ = _pace_reading(car, length, pit_laps, sector_starts)
    return ms, projected


def _pace_reading(car, length, pit_laps, sector_starts):
    """Return the estimate, live split flag and actual lap used as its reference."""
    previous = car.get("history", [])
    completed = car["lap"] - 1
    if completed < 1:
        # From a standing start, time divided by distance also extrapolates
        # the launch and the grid slot offset over the rest of the race.
        return 0, False, 0
    slow = set(car.get("slowLaps", ()))
    excluded = slow.union(pit_laps)
    source = completed
    reference = car["lastMs"] if 30000 <= car["lastMs"] <= 600000 else 0
    if not reference or completed in excluded or (len(previous) >= completed and not previous[completed-1][2] & 1):
        for n in range(min(completed, len(previous)), 0, -1):
            ms, _, valid = previous[n-1]
            if 30000 <= ms <= 600000 and valid & 1 and n not in excluded:
                reference, source = ms, n
                break
        else:
            return 0, False, 0
    # Straight-line speed cannot price braking zones. Without a timed reference,
    # wait for a completed lap. On lap two remove the measured launch difference.
    fraction = (car.get("distance") or 0) / length if length else 0
    if not sector_starts or not car.get("splits") or not car["splits"][0]:
        if (completed == 1 and car.get("launchDeltaMs") is not None and 2 not in excluded
                and not car.get("pit") and not car.get("invalid") and car.get("driverStatus",4) in (1,4)):
            adjusted = reference + car["launchDeltaMs"]
            if max(30000,car.get("currentMs",0)) <= adjusted <= 600000:
                return adjusted, True, source
        return reference, False, source
    elapsed = car.get("currentMs", 0)
    if (car["lap"] not in excluded and not car["pit"] and car.get("driverStatus",4) not in (0,2,3)
            and not car.get("invalid") and .04 <= fraction <= 1 and elapsed >= 2500):
        # Project only the unfinished sector by distance. Use this driver's measured
        # split distribution and the current lap's completed sectors for the rest.
        bounds = [0,*sector_starts,length]
        sector = sum(car["distance"] >= start for start in sector_starts)
        slow_laps = car.get("slowLaps", ())
        sectors = [times for n,(ms,times,v) in enumerate(previous[:completed],1)
                   if ms and v & 15 == 15 and all(times) and n not in pit_laps and n not in slow_laps][-3:]
        splits = car.get("splits",[])[:sector]
        if sectors and len(splits)==sector and all(splits) and elapsed >= sum(splits):
            normal = [median(row[i] for row in sectors) for i in range(3)]
            progress = (car["distance"]-bounds[sector])/(bounds[sector+1]-bounds[sector])
            sector_elapsed = elapsed - sum(splits)
            sector_time = sector_elapsed + (1-progress)*normal[sector]
            if len(sectors)==1:
                sector_time=max(sector_elapsed,normal[sector])
            if len(sectors) >= 2 and car["lap"] not in slow_laps:
                # Distance progress is biased by braking zones and long straights.
                # Bound its projection by observed sector times, scaled by this
                # lap's completed splits. The elapsed clock is always a floor.
                ratio = sum(splits)/sum(normal[:sector]) if sector else 1
                observed = [row[sector] for row in sectors]
                low = min(observed) * min(1, ratio)
                high = max(observed) * max(1, ratio)
                sector_time = max(sector_elapsed, min(high, max(low, sector_time)))
            estimate = round(sum(splits) + sector_time + sum(normal[sector+1:]))
            if 30000 <= estimate <= 600000:
                return estimate, True, source
        # Incomplete splits cannot improve a measured lap.
    return reference, False, source


def strategy_paces(active, raw, excluded):
    """A standing start moves the observed gap once, not the remaining lap pace."""
    readings = [
        _pace_reading(c, raw["length"], excluded[c["slot"]], raw.get("sectorStarts"))
        for c in active
    ]
    uncorrected = [source == 1 and not split for _, split, source in readings]
    if not any(uncorrected):
        return [(ms, split) for ms, split, _ in readings], None
    # Prefer completed flying laps or corrected split estimates. If everyone
    # has only launched, the field median is a common provisional clock.
    # Never manufacture a reference for a car with no measured lap.
    flying = [ms for ms, split, source in readings if ms and (source > 1 or split)]
    reference = int(median(flying or [ms for ms, _, _ in readings if ms]))
    return [
        (reference if launch else ms, split)
        for (ms, split, _), launch in zip(readings, uncorrected, strict=True)
    ], {"cars": sum(uncorrected), "referenceMs": reference, "flyingCars": len(flying)}


def pit_laps(raw, car):
    # The recorded old-set end precedes the pit-entry lap. Timing includes
    # service across the line, so both the entry and exit lap are contaminated.
    entries = [end + 1 for end, _ in car.get("stints", []) if end < 255]
    if car["slot"] == raw["player"]:
        entries.extend(p[0] for p in raw.get("pitComparisons", []))
    return {n for entry in entries for n in (entry, entry+1)}


def fitted_set(car):
    return next((s for s in car.get("tyreSets", ()) if s[5] and
                 (car.get("compound") not in COMPOUNDS or s[0] == car["compound"])), None)


def session_uncertainty(raw, me, rows, lap):
    """Estimate a remaining-race margin from clean relative pace in this race."""
    left = raw["totalLaps"] - lap + 1
    def clean_times(car):
        blocked = pit_laps(raw, car) | set(car.get("slowLaps", ()))
        if car is me:
            blocked.update(atypical_laps(raw, me, blocked))
        return {n: ms for n, (ms, _, valid) in enumerate(car.get("history", ()), 1)
                if max(2, lap-6) <= n < min(lap, car["lap"]) and valid & 1 and n not in blocked
                and 30000 <= ms <= 600000}
    own = clean_times(me)
    drift = []
    for car in rows:
        if car is me or car["lap"] != lap or abs(car["position"] - me["position"]) > 2:
            continue
        rival = clean_times(car)
        gaps = {n: own[n] - rival[n] for n in own.keys() & rival.keys()}
        drift.extend(abs(delta - gaps[n-1]) for n, delta in gaps.items() if n-1 in gaps)
    # Project observed one-lap drift conservatively over the remaining horizon.
    # Pit variability comes from this session and neutralisation state only.
    losses = raw.get("sessionFieldPitLossMs") or []
    pit = [abs(v - round(median(losses[:i]))) for i,v in enumerate(losses) if i]
    for obs in raw.get("pitWork", {}).values():
        entry = obs.get("entryScenarios")
        if (entry and obs.get("lossIncluded") and obs.get("safety") == raw["safety"]
                and obs.get("measuredLossMs") is not None):
            pit.append(abs(entry[0][1] - obs["measuredLossMs"]))
    scope="current-race"
    if not pit:
        intervals=[s[1] for s in (raw.get("serviceForecast") or ()) if s[1]>0]
        if intervals and max(intervals)>min(intervals):
            scope="service-scenario"
            pit.append(max(intervals)-min(intervals))
    return {"paceMs": p75(drift)*left if drift else None, "paceTail": max(drift)*left if drift else None,
            "exitMs": p75(pit) if pit else None, "exitTail": max(pit) if pit else None,
            "unitPaceMs": p75(drift) if drift else None, "unitTailMs":max(drift) if drift else None,
            "paceSamples":len(drift), "exitSamples":len(pit),
            "paceScope": "current-race-estimate", "exitScope": scope, "horizon": left}


def wheel_limit(wheels, rates, phase=0):
    if not wheels or not rates or len(rates)!=4 or len(wheels)!=4:
        return None
    if max(wheels)>=75:
        return 0
    return min((max(0,int(phase + (75-w)/r)) for w,r in zip(wheels,rates) if r>0),default=None)


def set_life(metric, wear, game_life, wheels=None, phase=0):
    """Race and grid use the same worst-wheel constraint. Unknown is not zero."""
    limits = [game_life] if game_life is not None else []
    if metric.get("wearLaps", 0)>=2:
        observed = wheel_limit(wheels or [wear]*4,metric.get("wheelRates"),phase)
        if observed is not None:
            limits.append(observed)
    return min(limits,default=None)


def measured_wear_life(car, phase):
    """Full lap ends reachable before the existing 75% wear reserve."""
    wheels = car.get("wheelWear")
    samples = car.get("completedWear")
    if not wheels or samples is None:
        return None
    if max(wheels) >= 75:
        return 0
    if len(samples) < 3:
        return None
    # Only the rate is smoothed. The remaining rubber includes every slide.
    rates = [median(values) for values in zip(*samples, strict=True)]
    return wheel_limit(wheels,rates,phase)


def current_tyre(car):
    compound = car.get("compound")
    fitted = fitted_set(car)
    stints = car.get("stints", ())
    current = stints[-1][1] if stints and stints[-1][0] == 255 else None
    if compound not in COMPOUNDS:
        compound = fitted[0] if fitted else current
    age = car.get("age")
    if age is None and compound in COMPOUNDS and current == compound and car.get("tyreDataPublic"):
        first_lap = max((n+2 for n,_ in stints if n<255),default=1)
        age = max(0, car["lap"]-first_lap)
    return COMPOUNDS.get(compound), age


def available_sets(car):
    sets = []
    for compound, wear, available, life, delta, fitted in car.get("tyreSets", ()):
        if available and not fitted and life and compound in COMPOUNDS:
            sets.append((COMPOUNDS[compound], delta, life, wear))
    sets.sort(key=lambda s: (-s[2],s[1],s[3]))
    return [(key, delta, life) for key, delta, life, _ in sets]


def annotate_wear(plan, car, rates):
    """Use the same set ordering as the race simulation; wear and life are different units."""
    inventory = sorted((s for s in car.get("tyreSets", ()) if s[2] and not s[5] and s[3]),
                       key=lambda s: (-s[3], s[4], s[1]))
    lap = car["lap"]
    fitted = fitted_set(car)
    sets = [(lap, fitted, True)]
    for stop in plan.get("stops", ()):
        selected = next((s for s in inventory if COMPOUNDS.get(s[0]) == stop["tyre"]), None)
        if selected:
            inventory.remove(selected)
        sets.append((stop["lap"] + 1, selected, False))
    result = {}
    for first, last, tyre, reason in plan.get("tyreIssues", ()):
        if reason != "life":
            continue
        start, tyre_set, current = next(s for s in reversed(sets) if s[0] <= first)
        if not tyre_set or COMPOUNDS.get(tyre_set[0]) != tyre:
            continue
        length = last - start + 1
        life = tyre_set[3]
        wear = max(car.get("wheelWear") or [tyre_set[1]]) if current else tyre_set[1]
        rate = rates.get(tyre, {}).get("wearPct")
        result[first] = {"wearPct": min(100, round(wear + length * rate, 1)) if rate else None,
                         "excessPct": round(100 * (length-life) / life, 1) if life else None}
    plan["wearRisk"] = result


def compound_slopes(car, exclude):
    """Within-stint lap differences; never compare laps across a tyre change."""
    history = car.get("history", ())
    trends = {}
    start = 1
    for end, compound in car.get("stints", ()):
        last = min(car["lap"]-1, end, len(history))
        tyre = COMPOUNDS.get(compound)
        for n in range(max(3,start+1),last+1):
            a, b = history[n-2:n]
            if (tyre and n not in exclude and n-1 not in exclude and a[2]&1 and b[2]&1
                    and all(30000 <= row[0] <= 600000 for row in (a,b))):
                trends.setdefault(tyre,[]).append(b[0]-a[0])
        start = end+1
    return [(tyre,round(median(values)),min(len(values),255)) for tyre,values in trends.items()]


def surface_for(weather):
    return 2 if weather in (4,5) else int(weather == 3)


def weather_laps(samples, lap, elapsed_ms, pace_ms, total):
    """First lap starting at or after each forecast time, measured from this snapshot."""
    result = {}
    for minutes, weather, chance in sorted(samples):
        if minutes > 0 and 0 <= weather < 6 and (weather < 3 or chance >= 50):
            at = lap + ceil((minutes * 60000 + elapsed_ms) / pace_ms)
            if at <= total:
                result[at] = surface_for(weather)
    return result


def strategy_weather_laps(raw, lap, elapsed_ms, pace_ms):
    """Price a persistent rain front between two forecasts on the same race clock.

    A sample describes the surface at that minute, not the exact instant
    it starts raining. Use the midpoint only for a corroborated short-term
    transition. The measured crossover still controls an immediate wet call.
    """
    samples = sorted(raw.get("weatherOutlook", ()))
    total = raw["totalLaps"]
    if not 30000 <= pace_ms <= 600000 or elapsed_ms < 0:
        return {}
    result = weather_laps(samples, lap, elapsed_ms, pace_ms, total)
    if (raw.get("forecastApproximate") is not False or raw.get("weather") != 2
            or raw.get("safety") or raw.get("yellow") or len(samples) < 3
            or tuple(samples[0][:2]) != (0, 2)
            or any(a[0] >= b[0] for a, b in pairwise(samples))):
        return result
    for (left, dry, _), (right, rain, chance), (after, follow, support) in zip(
            samples, samples[1:], samples[2:]):
        if right > 10 or dry >= 3:
            break
        if rain < 3:
            continue
        if (rain != 3 or not 3 <= follow <= 5 or chance + support < 100 or support < 50
                or not 0 < right - left <= 5 or not 0 < after - right <= 5
                or right * 60000 + elapsed_ms > (total - lap + 1) * pace_ms):
            break
        first = lap + ceil(((left + right) * 30000 + elapsed_ms) / pace_ms)
        if lap + 2 <= first < total:
            result.setdefault(first, 1)
        break
    return result


def rain_window(raw, lap, elapsed_ms, pace_ms, outlook):
    """One reported wet interval on the current session clock.

    Treat the game's rain percentage as a model weight for this interval.
    Preserve the next independent forecast and all current measurements.
    """
    if raw.get("weather") not in (0, 1, 2) or not 30000 <= pace_ms <= 600000:
        return None
    total = raw["totalLaps"]
    reports = sorted(raw.get("weatherOutlook", ()))
    previous = lap
    for i, (minutes, weather, pct) in enumerate(reports):
        if minutes <= 0 or not 0 <= weather <= 5 or not 0 <= pct <= 100:
            continue
        at = lap + ceil((minutes * 60000 + elapsed_ms) / pace_ms)
        if weather < 3:
            previous = at
            continue
        start = min((n for n, surface in outlook.items() if previous < n <= at and surface),
                    default=at)
        until = next((lap + ceil((m * 60000 + elapsed_ms) / pace_ms) - 1
                      for m, _, _ in reports[i + 1:] if m > minutes), total)
        if lap < start <= min(total, until):
            return start, min(total, until), surface_for(weather), pct
        break
    return None


def race_fuel(raw, car, lap, profiles):
    total = raw["totalLaps"]
    surface = surface_for(raw["weather"])
    surfaces = [surface] * total
    outlook = raw.get("weatherOutlook", ())
    if outlook:
        pace = car.get("lastMs")
        if not pace or not 30000 <= pace <= 600000:
            pace = next((r["paceMs"] for r in profiles.get(surface, {}).get("tyres", {}).values() if r.get("paceMs")), None)
        if pace:
            for n, s in sorted(weather_laps(outlook, lap, car.get("currentMs", 0), pace, total).items()):
                surfaces[n-1:] = [s] * (total-n+1)
    x = lap - 1
    if raw.get("length") and car.get("distance") is not None:
        x += max(0, min(0.999, car["distance"]/raw["length"]))
    return fuel_estimate(profiles, surfaces, x, car)


def race_kind(raw):
    """Type 15 is shared by F1 sprints and Grands Prix in career telemetry."""
    if raw.get("originalDistance"):
        return raw.get("raceKind")
    if raw.get("sessionType") in (19, 20):
        return "sprint"
    if raw.get("sessionType") in (16, 17):
        return "race"
    if raw.get("sessionType") != 15:
        return None
    previous = raw.get("raceKind")
    rules = raw.get("strategyRules") or ()
    if rules and rules[0] not in (0, 3, 13):
        return "race"  # Preserve the existing policy for other series.
    # A distance preset scales both the 100 km sprint and the full GP distance.
    # Short races and sprints still need a one-lap match. A GP can exceed
    # the nominal distance even after scaling (the game's lap length and
    # calendar distance can disagree). Allow only modest *excess* mileage,
    # never promote a shortened or ambiguous session on this basis.
    scale = {4: .25, 5: .35, 6: .5, 7: 1}.get(raw.get("sessionLength"))
    length = raw.get("length")
    if rules and scale and length and length > 0:
        gp_metres = 260000 if raw.get("track") == 5 else 305000
        for kind, metres in (("sprint", 100000), ("race", gp_metres)):
            expected = scale * metres / length
            tolerance = max(1., expected * .10) if kind == "race" else 1.
            if -1 <= raw["totalLaps"] - expected <= tolerance:
                return kind if previous in (None, kind) else None
    return previous if previous in ("sprint","race") else None


def two_dry_required(raw):
    return raw.get("originalDistance",raw["totalLaps"]) > 5 and race_kind(raw) == "race"


def minimum_sets(raw):
    rules=raw.get("strategyRules") or ()
    return 3 if (raw.get("track")==5 and rules and rules[0]==0 and raw.get("originalDistance",raw.get("totalLaps",0))>5
                 and race_kind(raw)=="race") else 1


def legal_finish(raw, car, stops):
    history=car.get("stints",())
    used={COMPOUNDS.get(code) for _,code in history} - {None}
    used.add(current_tyre(car)[0])
    used.update(s["tyre"] for s in stops)
    used.discard(None)
    if max(1,len(history))+len(stops)<minimum_sets(raw):
        return False
    if used.intersection(("I","W")):
        return True
    if two_dry_required(raw) and len(used)<2:
        return False
    return all(used.intersection(group) for group in raw.get("requiredTyres",()))


def compound_change_due(raw, car):
    used = {COMPOUNDS.get(c) for _,c in car.get("stints",())} - {None}
    fitted = current_tyre(car)[0]
    if fitted:
        used.add(fitted)
    return (two_dry_required(raw) and raw["weather"] < 3
            and not used.intersection({"I","W"}) and len(used) < 2
            and (not car.get("pitStops") or bool(car.get("stints"))))


class PlanScore(NamedTuple):
    unavailable: bool
    negative_wins: int
    rank_sum: int
    worst_rank: int
    negative_gains: int
    shortfall: int
    traffic: bool
    stops: int
    remaining_ms: int


def plan_score(plan, position):
    ranks = plan["scenarioRanks"]
    gains = sum(rank < position for rank in ranks)
    unavailable = not plan.get("compoundRuleMet",True) or any(reason in ("stock","weather") for _,_,_,reason in plan.get("tyreIssues", ()))
    return PlanScore(unavailable, -ranks.count(1), sum(ranks), max(ranks), -gains, plan["lifeShortfall"],
                     bool(plan.get("traffic")), len(plan.get("stops", ())), plan["remainingMs"])


def recommend_plan(plans, position, late=None, tactic=None):
    plans = [p for p in plans if not plan_score(p, position).unavailable]
    if not plans:
        return None
    if late:
        wanted = [] if late["action"] == "stay" else [{"lap":late["lap"], "tyre":late["tyre"]}]
        matches = [p for p in plans if p.get("stops") == wanted]
        return min(matches, key=lambda p: plan_score(p, position))["id"] if matches else None
    if tactic and (tactic["strong"] or tactic["kind"] == "weather_bridge"):
        first = {"lap": tactic["at"], "tyre": tactic["tyre"]}
        matches = [p for p in plans if p.get("stops", [])[:1] == [first]
                   or (not p.get("stops") and p.get("stop") == first)]
        if matches:
            pick = min(matches, key=lambda p: plan_score(p, position))
            baseline = min(plans, key=lambda p: plan_score(p, position))
            if (tactic["kind"].startswith("weather") or
                    plan_score(pick, position)[:3] <= plan_score(baseline, position)[:3]):
                return pick["id"]
    return min(plans, key=lambda plan: plan_score(plan, position))["id"]


def late_stint_call(call):
    tyre = {"S":"softs", "M":"mediums", "H":"hards"}[call["tyre"]]
    action = "Stay out." if call["action"] == "stay" else f"Box this lap for {tyre}."
    laps = call["catchLaps"]
    if laps is None:
        threat = f"{call['rival']} should stay outside one second."
    elif laps == 0:
        threat = f"{call['rival']} is within one second."
    else:
        threat = f"{call['rival']} could close within one second in {laps} {'lap' if laps == 1 else 'laps'}."
    return (f"{action} {threat} Staying out projects P{call['stayFinish']}. "
            f"Boxing projects P{call['rejoin']} on exit, {call['passes']} on-track "
            f"{'pass' if call['passes'] == 1 else 'passes'} and P{call['boxFinish']} at the flag.")


def _pace_advantage(best, other):
    """Largest positive contribution to the modelled time gain over the runner-up."""
    first, second = best.get("timeCostsMs"), other.get("timeCostsMs")
    if not first or not second or best["remainingMs"] >= other["remainingMs"]:
        return None
    gains = {key: second.get(key,0) - first.get(key,0) for key in ("pit","ageing","pace","warmup","traffic","penalty")}
    if sum(gains.values()) != other["remainingMs"] - best["remainingMs"]:
        return None
    source = max(gains, key=gains.__getitem__)
    if source == "pit":
        if len(best["stops"]) < len(other["stops"]):
            return ("We save a pit stop." if len(other["stops"]) - len(best["stops"]) == 1
                    else "We lose less time making fewer stops.")
        return "We lose less time in the pits."
    if source == "ageing":
        return "We lose less pace as the tyres wear."
    if source == "traffic":
        return "We lose less time behind traffic on the out-lap."
    if source == "warmup":
        return "We lose less time bringing the replacement tyres up to pace."
    stops, rival = best["stops"], other["stops"]
    tyres = [s["tyre"] for s in stops]
    if tyres and tyres == [s["tyre"] for s in rival]:
        shifts = [s["lap"] - r["lap"] for s, r in zip(stops, rival, strict=True)]
        if max(shifts) > 0 and min(shifts) >= 0:
            return "We gain pace by stopping later."
        if min(shifts) < 0 and max(shifts) <= 0:
            return "We gain pace by stopping earlier."
    names = {"S":"softs", "M":"mediums", "H":"hards", "I":"intermediates", "W":"wets"}
    if len(tyres) == 2 and tyres[0] != tyres[1] and all(t in names for t in tyres):
        return f"We get better pace on {names[tyres[0]]} then {names[tyres[1]]}."
    return "We expect better pace across the stints."


def recommendation_reason(frame, *, detailed=False, labels=()):
    """Explain the first deciding score against the next ranked eligible plan."""
    forecast = frame.get("forecast") or {}
    if not labels:
        if frame.get("holdingPlan"):
            return "Stay on the accepted plan."
        if call := frame.get("strategyCall", forecast.get("lateStint")):
            return call["speech"]
    position = frame["cars"][frame["player"]].get("position")
    candidates = [p for p in forecast.get("plans", ()) if not p.get("codexExpired")
                  and (not labels or p["id"] in labels)]
    if not position or not candidates or not forecast.get("recommended"):
        return "No current race-plan comparison."
    if any(not p.get("scenarioRanks") or p.get("lifeShortfall") is None or p.get("remainingMs") is None for p in candidates):
        return "The recommendation breakdown is unavailable."
    ordered = sorted(candidates, key=lambda p: plan_score(p, position))
    best = ordered[0]
    if not labels and best["id"] != forecast["recommended"]:
        return "The recommendation breakdown is unavailable."
    if len(ordered) == 1:
        return f"Plan {best['id']} is the only available alternative."
    other = ordered[1]
    a, b = plan_score(best, position), plan_score(other, position)
    criterion = next((key for key in a._fields if getattr(a, key) != getattr(b, key)), None)
    if criterion == "unavailable" and other.get("compoundRuleMet") is False:
        return f"Plan {best['id']} meets the dry compound rule. Plan {other['id']} still needs a second compound."
    if not detailed:
        if criterion == "unavailable":
            stock = any(issue[3] == "stock" for issue in other.get("tyreIssues", ()))
            reason = "We have the sets it needs." if stock else "Its tyres suit the forecast weather."
        elif criterion == "negative_wins":
            reason = "We finish P1 in more scenarios."
        elif criterion == "shortfall":
            reason = ("The tyres should last each stint." if a.shortfall == 0 else
                      "It asks fewer laps beyond the tyres' expected life.")
        elif criterion == "traffic":
            reason = "We avoid projected rejoin traffic."
        elif criterion == "stops":
            reason = "We save a pit stop." if b.stops - a.stops == 1 else "We make fewer pit stops."
        elif criterion is None:
            return f"Plans {best['id']} and {other['id']} are tied in the forecast."
        else:
            reason = _pace_advantage(best, other)
            if reason is None:
                if criterion == "negative_gains":
                    reason = "We gain places in more scenarios."
                elif criterion == "rank_sum":
                    reason = "We expect to finish further up the field."
                elif criterion == "worst_rank":
                    reason = "We lose fewer places if things go against us."
                else:
                    reason = "The forecast gives it the edge, but the cause is unclear."
        return f"Plan {best['id']}. {reason}"
    pair = f"Plan {best['id']} versus Plan {other['id']}"
    if criterion == "unavailable":
        reasons = {i[3] for i in other.get("tyreIssues", ())}
        issue = "an unavailable tyre set" if "stock" in reasons else "a tyre mismatch for the forecast weather"
        return f"Plan {other['id']} has {issue}."
    if criterion == "negative_wins":
        return f"{pair}: finishes P1 in {-a.negative_wins} of {len(best['scenarioRanks'])} scenarios versus {-b.negative_wins}."
    if criterion == "negative_gains":
        return f"{pair}: gains places in {-a.negative_gains} of {len(best['scenarioRanks'])} scenarios versus {-b.negative_gains}."
    if criterion == "rank_sum":
        return (f"{pair}: average projected finish position "
                f"{a.rank_sum/len(best['scenarioRanks']):.1f} versus {b.rank_sum/len(other['scenarioRanks']):.1f}.")
    if criterion == "worst_rank":
        return f"{pair}: worst projected finish P{a.worst_rank} versus P{b.worst_rank}."
    if criterion == "shortfall":
        # The Rust shortfall also includes laps without a suitable spare set.
        return f"{pair}: estimated tyre coverage falls short by {a.shortfall} versus {b.shortfall} laps."
    if criterion == "traffic":
        return f"Plan {best['id']} avoids the projected rejoin traffic on Plan {other['id']}."
    if criterion == "stops":
        return f"{pair}: {a.stops} remaining stops versus {b.stops}."
    if criterion == "remaining_ms":
        seconds = (b.remaining_ms-a.remaining_ms)/1000
        delta = f"{seconds:.2f}" if seconds >= 0.01 else f"{seconds:.3f}"
        return f"Plan {best['id']} is projected to finish {delta} seconds sooner than Plan {other['id']}."
    return f"{pair}: tied across all forecast criteria."


def traffic_cost(raw, active, lap):
    """Observed delay while following within a second on this circuit.
    Compare the same car's adjacent clean laps within one stint. Reconstruct
    gaps only when both cars have the complete start-to-line history.
    """
    if lap<4 or raw.get("safety") or raw.get("weather",0)>=3:
        return None,0
    times={}
    for car in active:
        hist=car.get("history",())
        if len(hist)<lap-1 or car["lap"]<lap-1:
            continue
        elapsed=0
        excluded=pit_laps(raw,car) | set(car.get("slowLaps",()))
        for n,(ms,_,valid) in enumerate(hist[:lap-1],1):
            if not 30000<=ms<=600000:
                break
            elapsed+=ms
            if n>=max(1,lap-8) and n not in excluded and valid&1:
                times.setdefault(n,[]).append((elapsed,car["slot"],ms))
    costs=[]
    previous={}
    for n in sorted(times):
        front=None
        current={}
        for total,slot,ms in sorted(times[n]):
            blocked=front is not None and total-front<1000
            prev=previous.get(slot)
            if prev and prev[0]==n-1 and n>=3 and prev[1]!=blocked:
                costs.append(ms-prev[2] if blocked else prev[2]-ms)
            current[slot]=(n,blocked,ms)
            front=total
        previous=current
    # Shrink noisy samples toward the existing one-second passing budget.
    if len(costs)<3:
        return None,len(costs)
    return round((3000+max(0,median(costs))*len(costs))/(3+len(costs))),len(costs)


def recent_split_start(car):
    # The last dry stint is not a reference for grip on the fitted wet tyres.
    lap = car["lap"]
    first = max((end + 2 for end, _ in car.get("stints", ()) if end < 255), default=1)
    return max(first, lap - 4, lap - (current_tyre(car)[1] or 0))


def crossover_evidence(raw, active, me, private, surface):
    """Count visible mounted tyres. Two clean slow sectors distinguish grip loss from a slide."""
    groups = (("M", "H", "S"), ("I",), ("W",))
    tyres = [current_tyre(c)[0] for c in active if c is not me and c["code"] not in private
             and not c["pit"] and abs(c["lap"] - me["lap"]) <= 1]
    evidence = {"targetCars": sum(t in groups[surface] for t in tyres),
                "visibleCars": len(tyres), "gripLoss": False, "setDeltaMs": {}}
    for tyre, delta, _ in available_sets(me):
        if tyre in groups[surface]:
            evidence["setDeltaMs"].setdefault(tyre, delta)
    lap = me["lap"]
    excluded = pit_laps(raw, me) | set(me.get("slowLaps", ()))
    if (me["pit"] or me.get("invalid") or raw.get("safety") or lap in excluded
            or not current_tyre(me)[1]):
        return evidence
    splits = me.get("splits") or ()
    bad = 0
    start = recent_split_start(me)
    for i, sector in enumerate(splits[:2]):
        baseline = [s[i] for n, (_, s, v) in enumerate(me.get("history", ())[:lap - 1], 1)
                    if n >= start and v & (2 << i) and s[i] and n not in excluded]
        if len(baseline) >= 2 and sector and sector > 1.10 * median(baseline):
            bad += 1
    evidence["gripLoss"] = bad >= 2
    return evidence


def tactic_inputs(raw, active, paces, me, private):
    lap = me["lap"]
    visible = {c["position"]: c for c, (ms, _) in zip(active, paces, strict=True)
               if ms and c["code"] not in private and c["lap"] == lap}
    pos = me["position"]
    recent, sectors, warm, serviced = [], [], {}, []
    mates = [c["code"] for c in active if c != me and me.get("teamKey") is not None
             and c.get("teamKey") == me["teamKey"]]
    for c in visible.values():
        tyre, age = current_tyre(c)
        used = {COMPOUNDS.get(code) for _,code in c.get("stints", ())} - {None}
        if c.get("pitStops") and (len(used)>1 or used.intersection(("I","W"))):
            serviced.append(c["code"])
        if c != me and (c["pit"] or (c.get("pitStops") and age in (0, 1))):
            recent.append(c["code"])
        blocked = pit_laps(raw, c) | set(c.get("slowLaps", ()))
        hist = c.get("history", ())[:lap-1]
        # Compare S1 against this driver's own recent S1. Never mix sectors
        # or attribute a split from before the last tyre change to a new set.
        split = (c.get("splits") or [0])[0]
        start = recent_split_start(c)
        baseline = [s[0] for n, (_, s, v) in enumerate(hist, 1)
                    if n >= start and v & 2 and s[0] and n not in blocked]
        if split and baseline and age and lap not in blocked and not c.get("invalid") and not c["pit"]:
            sectors.append((tyre, split - round(median(baseline))))
        for (end, _), (last, code) in pairwise(c.get("stints", ())):
            first = end + 3
            if code not in COMPOUNDS or first+1 > min(len(hist), last) or blocked.intersection((first, first+1)):
                continue
            a, b = hist[first-1:first+1]
            if a[2]&1 and b[2]&1 and 30000 <= min(a[0], b[0]) and max(a[0], b[0]) <= 600000:
                warm.setdefault(COMPOUNDS[code], []).append(a[0]-b[0])
    return {"position": pos, "ahead": visible.get(pos-1, {}).get("code"), "behind": visible.get(pos+1, {}).get("code"),
                "recent": recent, "warmup": [(t,max(0,min(3000,round(median(v))))) for t,v in warm.items()],
                "sectors": sectors, "teammate": mates[0] if len(mates)==1 else None, "serviced_rivals": serviced}


def rival_evidence(raw, active, me, private, surface):
    """Completed stints only. Keep the opponent's own clock for timing assessment."""
    public = [c for c in active if c["code"] not in private and c is not me
              and c.get("tyreDataPublic") is not False]
    histories = []
    for c in public:
        previous = 0
        for i, (end, code) in enumerate(c.get("stints", ())):
            # History stores the last lap before pit entry. Compare pit-to-pit
            # lengths and don't treat an unfinished visit as a completed leg.
            at = end + 1
            if end == 255 or at >= c["lap"] or at <= previous:
                break
            if code in COMPOUNDS and at not in c.get("neutralStops", ()):
                histories.append((c, i, code, at - previous))
            previous = at
    evidence = []
    for c in public:
        _, age = current_tyre(c)
        if age is None or c.get("pit") or not c.get("lap"):
            continue
        done = c.get("pitStops", 0)
        peers = [(length, other.get("teamKey") is not None and other.get("teamKey") == c.get("teamKey"), stage == done)
                 for other, stage, code, length in histories
                 if other is not c and code == c.get("compound") and not surface]
        previous = next((n for driver, stage, code, n in reversed(histories)
                         if driver is c and stage == done - 1 and code in (16, 17, 18)), None)
        evidence.append({"code": c["code"], "lap": c["lap"], "done": done, "age": age, "peers": peers,
                             "patterns": raw.get("rivalPatterns",{}).get((c.get("compound"),done),[]) if not surface else [],
                             "minimum": max(0,minimum_sets(raw)-done-1), "previous": previous,
                             "wear": max(c.get("wheelWear") or (), default=None) if "completedWear" in c else None})
    return evidence


def neutral_stint_starts(active, public):
    """Observed SC/VSC service and an unused, available like-for-like set."""
    eligible = {e["code"] for e in public if e["done"] and e["previous"] is None}
    starts = []
    for c in active:
        if (c["code"] not in eligible or c.get("tyreDataPublic") is not True or c.get("pit")
                or not c.get("neutralStops") or c.get("compound") not in (16, 17, 18)):
            continue
        history = c.get("stints", ())
        completed = [end + 1 for end, _ in history if end < 255]
        if (not completed or len(completed) != c.get("pitStops") or len(history) != len(completed) + 1
                or tuple(history[-1]) != (255, c["compound"])
                or any(a >= b for a, b in pairwise(completed))
                or completed[-1] in c.get("exceptionalStops", ())
                or completed[-1] not in c["neutralStops"] or not 0 < completed[-1] < c["lap"]):
            continue
        # A used spare would understate the original stint budget.
        life = max((n for code, wear, available, n, _, fitted in c.get("tyreSets", ())
                    if code == c["compound"] and available and not fitted and wear == 0), default=0)
        if life:
            starts.append((c["code"], completed[-1], life))
    return starts


def rival_measurements(raw, active, public, gaps, surface):
    """Driver-local, line-aligned observations only. No later or private states."""
    public = {e["code"] for e in public}
    visible = [c for c in active if c["code"] in public and c.get("tyreDataPublic") is not False]
    fitted = (("S", "M", "H"), ("I",), ("W",))[surface]
    switched = sum(current_tyre(c)[0] in fitted for c in visible)
    result = []
    length = raw.get("length") or 0
    for car in visible:
        name, age = current_tyre(car)
        distance = car.get("distance") or 0
        phase = distance / length if 0 <= distance < length else 0.
        # The status packet may still be one lap behind the first timing
        # packet. Never reset the actual age of a used starting set.
        earlier = [end+1 for end,_ in car.get("stints", ()) if end < 255]
        run = car["lap"] - 1 - (earlier[-1] if earlier else 0)
        lag = int(run == age + 1 and len(earlier) == car.get("pitStops",0))
        ahead = gaps.get(car["position"]-1)
        gap = gaps.get(car["position"])
        traffic = gap is not None and ahead is not None and 0 <= gap - ahead < 1000
        result.append({"code":car["code"],"phase":phase, "lag":lag,
                       "wheels":car.get("wheelWear") if "completedWear" in car else None,
                       "changes":list(car.get("completedWear", ()))[:5],
                       "traffic": traffic, "switched": switched - int(name in fitted),
                       "visible":len(visible)-1, "caution":bool(raw.get("safety") or raw.get("yellow"))})
    return result


def forecast(raw, rows, me, surface, stops, pit_ms, proposal=None, committed=None, horizons=None, directions=False, live_life=None, explore=False, *, restart_probe=()):
    active = [r for r in rows if r["result"] == 2]
    lap = me["lap"]
    if not 0 < lap < raw["totalLaps"] or me not in active or me["pit"]:
        return None, "In pit lane" if me["pit"] else None
    if raw.get("forecastGaps"):
        gaps = dict(raw["forecastGaps"])
    elif raw["comparableLaps"]:
        gaps = {c["position"]: c.get("raceGapMs", c["gapMs"]) for c in active}
    else:
        return None, "Waiting for timing gaps"
    if any(gaps.get(c["position"]) is None for c in active):
        return None, "Waiting for timing gaps"
    # Flashback restores lap packets before the tyre history and inventory.
    # Wait for both before pricing another stop on a car that already serviced.
    if (not me.get("tyreSets") and not me.get("stints") and not me.get("history")
            and any(e[1] == "FLBK" and e[3] == lap for e in raw.get("events", ()))):
        return None, "Waiting for tyre history"
    if me.get("pitStops") and (not me.get("stints") or not fitted_set(me)):
        return None, "Waiting for tyre history"
    # Use a strategy-only copy. The DDU, tyre inventory, wear and race order
    # continue to show what actually happened, including the anomalous lap.
    excluded = {c["slot"]: pit_laps(raw,c) | set(c.get("slowLaps", ())) for c in active}
    atypical = atypical_laps(raw,me,excluded[me["slot"]])
    if atypical:
        idx = active.index(me)
        excluded[me["slot"]].update(atypical)
        me = dict(me, slowLaps=sorted(excluded[me["slot"]]))
        active[idx] = me
    paces, launch_reference = strategy_paces(active, raw, excluded)
    player_idx = active.index(me)
    fp_rates = me.get("practiceRates", {})
    current_rate = fp_rates.get(current_tyre(me)[0], {})
    if not paces[player_idx][0] and any(ms for ms, _ in paces) and current_rate.get("paceMs"):
        paces[player_idx] = current_rate["paceMs"], False
    observed = [ms for ms, _ in paces if ms > 0]
    if not observed:
        return None, "Waiting for first completed race lap" if lap == 1 else "Waiting for pace"
    field = []
    fitted_lives = []
    samples_used = 0
    player_pace_laps = []
    private = []
    observations = []
    for car, (pace, _) in zip(active, paces):
        tyre, age = current_tyre(car)
        if age is None or not tyre or (car is not me and car.get("tyreDataPublic") is False):
            if car == me:
                return None, "Waiting for tyre data"
            # Keep this car in the rank calculation using its observed gap and pace.
            # A neutral model baseline is internal; withhold its tyre-specific predictions.
            private.append(car["code"])
            tyre, age = tyre or "M", 0
        reference = pace or int(median(observed))
        # Simulate everyone from the player's lap using the observed leader gaps.
        age_at_start = max(0, age + lap - car["lap"])
        exclude = excluded[car["slot"]]
        start = max(2, car["lap"]-age, 1+max((end for end,_ in car.get("stints",[]) if end < 255), default=0))
        samples = [(age-(car["lap"]-n), ms) for n,(ms,_,valid) in enumerate(car.get("history", []),1)
                   if start <= n < car["lap"] and n not in exclude and valid & 1 and 30000 <= ms <= 600000][-5:]
        field.append((car["code"], gaps[car["position"]], tyre, age_at_start, reference, samples))
        fitted = fitted_set(car)
        if fitted:
            fitted_lives.append((car["code"], live_life if car == me and live_life is not None else fitted[3]))
        if car == me:
            samples_used = len(samples)
            player_pace_laps = [(lap - age + sample_age, ms) for sample_age, ms in samples[-2:]]
        slopes = compound_slopes(car,exclude)
        if car is me:
            measured_tyres = {t for t, _, _ in slopes}
            slopes += [(t, metric["trendMs"], min(255,metric["pairs"])) for t,metric in fp_rates.items()
                       if t not in measured_tyres and metric.get("pairs", 0) >= 2]
        observations.append((car["code"],available_sets(car),car.get("penalties",(0,0,0))[0],
                             car.get("servePenalty",False),car["pit"] or car.get("driverStatus")==2,car.get("accruedPitLossMs"),
                             slopes))
    # Public, completed dry stints only. Do not use unrevealed tyre data.
    rivals = rival_evidence(raw, active, me, private, surface)
    stock = available_sets(me)
    mandatory = [c["code"] for c in active if compound_change_due(raw, c)]
    if restart_probe:
        # The observer verified a second dry compound, not a pit-lane visit.
        # Leave the real stint history untouched for pace, wear and peer timing.
        mandatory = [code for code in mandatory if code not in restart_probe]
    serviced = me["code"] not in mandatory
    if me.get("tyreSets") and not stock and not serviced:
        return None, "No available tyre set"
    player_pace = paces[active.index(me)][0] or int(median(observed))
    elapsed_ms = me.get("currentMs",0)
    distance = me.get("distance")
    length = raw.get("length")
    # Use the player's whole-lap estimate and game clock at a clean timing point.
    # On a pit/neutralised lap elapsed time includes delays already paid.
    fraction = max(0.0, min(1.0, 1 - elapsed_ms / player_pace))
    if (length and distance is not None and 0 <= distance <= length
            and (lap in pit_laps(raw,me) or lap in me.get("slowLaps",()) or not 0 < elapsed_ms < player_pace)):
        fraction = 1 - distance/length
    outlook = strategy_weather_laps(raw, lap, round((1-fraction)*player_pace), player_pace)
    current_services = raw.get("serviceForecast")
    current_losses = [(ms, n) for _, ms, n in current_services] if current_services else None
    behind = next((c for c, (pace, _) in zip(active, paces, strict=True)
                   if c["position"] == me["position"] + 1 and c["lap"] == lap and pace), None)
    late_context = None
    if behind and length and distance is not None and 0 <= distance <= length and not raw.get("paused"):
        late_context = (fraction, behind["code"])
    pass_ms,pass_n=traffic_cost(raw,active,lap)
    pass_ms, battle = battle_cost(raw,active,lap,pass_ms,excluded)
    result = f125_core.race_forecast(field, active.index(me), (lap, raw["totalLaps"]),
                                     (surface, False, raw["safety"] in (1,2)), pit_ms, stops,
                                     (sorted(outlook.items()),stock,fitted_lives,None),
                                     (observations,raw["neutralPitLoss"][0] if raw.get("neutralPitLoss") else None),None if isinstance(proposal, list) else proposal,
                                     [current_losses, raw.get("greenServiceLosses")],serviced,proposal if isinstance(proposal,list) else None,late_context,
                                     tactic_inputs(raw, active, paces, me, private) if not raw.get("paused") else None,
                                     committed,horizons,fraction,mandatory,
                                     [(c["code"], c.get("pitTyresChanged") is True, c["pitEntryLap"] < min(lap, c["lap"]))
                                     for c in active if "pitEntryLap" in c and c["code"] not in private],private,directions,pass_ms,
                                     [r for r in rivals if r["code"] in restart_probe] if restart_probe else rivals,
                                     rival_measurements(raw, active, rivals, gaps, surface), explore,
                                     (battle['passes'],battle['held']) if battle else None,entry_only=bool(restart_probe),
                                     delay_inputs=exit_forecast.strategy_delays(raw, active, me) if explore else None,
                                     neutral_starts=neutral_stint_starts(active, rivals),
                                     rain_front=rain_window(raw, lap, round((1-fraction)*player_pace),
                                                            player_pace, outlook) if explore else None)
    if restart_probe:
        return result, None
    if launch_reference and result.get("rankModel"):
        result["rankModel"]["launchReference"] = launch_reference
    if not surface and raw.get("forecastApproximate") is False:
        rain = min((n for n, condition in outlook.items() if condition), default=None)
        if rain is not None:
            result["rainFromLap"] = rain
    if weather := result.get("weatherEvidence"):
        weather.update(crossover_evidence(raw, active, me, private, surface))
    result["passingSamples"]=pass_n
    result["trafficEvidence"]=battle
    result["excludedPaceLaps"]=[(n,reason) for n,reason in atypical.items()]
    same_lap={c["code"] for c in active if c["lap"]==lap}
    exits=result.get("tyreExits") or []
    if exits and current_losses and current_losses[0][1]:
        exits[0]["validation"]=raw.get("tyreLossValidation")
    for row in result.get("tyreExits", [])[:4]:
        if "lapPaceMs" in row:
            row["lapPaceMs"]=[(code,ms) for code,ms in row["lapPaceMs"] if code in same_lap]
    for p in [*result["plans"], *result.get("searchOptions", ()), *result.get("neutralOptions", ()), *result.get("weatherOptions", ()), *([result["basePlan"]] if "basePlan" in result else [])]:
        p["timeLeftMs"] = p["remainingMs"]
        at, tyre = p["stop"]
        p["stop"] = {"lap": at, "tyre": tyre}
        p["stops"] = [{"lap": n, "tyre": t} for n,t in p["stops"]]
        if me.get("tyreSets") and not stock:
            for i, stop in enumerate(p["stops"]):
                end = p["stops"][i+1]["lap"] if i+1 < len(p["stops"]) else raw["totalLaps"]
                p["tyreIssues"].append((stop["lap"]+1, end, stop["tyre"], "stock"))
        if not legal_finish(raw,me,p["stops"]):
            p["compoundRuleMet"]=False
    if committed is not None and not legal_finish(raw,me,[{"tyre":t} for _,t in committed]):
        result.update(acceptedAvailable=False,acceptedRuleMet=False,canStretchFittedSet=False)
        result.pop("acceptedMs", None)
        result.pop("acceptedExpectation", None)
        result.pop("_holdTimes", None)
        result.pop("rankBoundaries", None)
    if proposal and not isinstance(proposal,list):
        result["codexPlan"] = result["plans"].pop()
    result["attackOptions"] = [p for p in result["plans"] if p["id"] in ("Box","Extend","Stay")]
    result["plans"] = [p for p in result["plans"] if p["id"] not in ("Box","Extend","Stay")]
    late = result.get("lateStint")
    if late:
        late["lap"] = lap
        late["speech"] = late_stint_call(late)
    candidates = result["plans"]
    if directions:
        for row in candidates:
            row["directionAvailable"] = usable_direction(row)
        candidates = [p for p in candidates if p["id"] != "C" and p["directionAvailable"]]
    result["recommended"] = recommend_plan(candidates, me["position"], late, result.get("tactic"))
    if directions and not result["recommended"]:
        result["recommended"] = recommend_plan(candidates, me["position"])
    result["cleanSamples"] = samples_used
    result["playerPaceLaps"] = player_pace_laps
    result["inventoryKnown"] = bool(me.get("tyreSets"))
    result["serviced"] = serviced
    result["compoundChangeRequired"] = not serviced
    if any(code in private for code in result["cutRivals"]):
        result["cutScenarios"] = {}
    for code in private:
        result["rivals"].pop(code, None)
    result["privateRivals"] = len(private)
    result["partialLap"] = paces[active.index(me)][1]
    return result, None


class ExitTrends:
    """Compare successive forecasts for the same pit lap, neighbour and side."""

    def __init__(self):
        self.key = self.stamp = None
        self.current = {}
        self.previous = {}

    def update(self, frame, stamp):
        key = (frame["session"], frame["player"], frame["mode"])
        if key != self.key or (self.stamp is not None and stamp < self.stamp):
            self.current, self.previous, self.stamp = {}, {}, None
        self.key = key
        if stamp != self.stamp:
            self.previous, self.current = self.current, {}
            self.stamp = stamp
        basis = frame.get("predictionLap", frame["lap"])
        for offset, row in enumerate((frame.get("forecast") or {}).get("tyreExits", ())):
            for side, field in (("ahead", "before"), ("behind", "after")):
                gap = row[side + "GapMs"]
                if gap is None:
                    continue
                target = (basis + offset, side, row[field])
                prior = self.previous.get(target, gap)
                row[side + "Trend"] = "closing" if gap < prior else "opening" if gap > prior else "steady"
                self.current[target] = gap


class PlanDisplay:
    """Keep the last displayed plans separately from actionable forecasts."""

    def __init__(self):
        self.key = None
        self.last = None
        self.in_pit = False
        self.trends = ExitTrends()

    def update(self, frame, raw):
        if (not frame or frame["player"] < 0 or not frame["isRace"] or frame["mode"] != "race"
                or not any(c["slot"] == raw["player"] and c["result"] == 2 for c in raw["cars"])
                or frame["lap"] >= frame["totalLaps"]):
            self.key = self.last = None
            self.in_pit = False
            self.trends = ExitTrends()
            return
        car = frame["cars"][frame["player"]]
        completed = sum(stop["exitMs"] is not None for stop in frame["pitComparisons"])
        key = (frame["session"], raw["player"], frame["trackId"], completed, car["tyre"])
        same_visit = car["pit"] and self.key and self.key[:-1] == key[:-1]
        if (self.key != key and not same_visit) or (self.in_pit and not car["pit"]):
            self.key, self.last = key, None
        self.in_pit = car["pit"]
        if frame["forecast"]:
            self.trends.update(frame, raw.get("accepted", 0))
            self.last = {**frame["forecast"], "lap": frame.get("predictionLap", frame["lap"]), "startTyre": car["tyre"]}
        elif self.last:
            rows = self.last["plans"]
            def missed(row):
                stop = next(iter(row.get("stops") or ()), None)
                return not self.in_pit and row.get("codexReason") and stop and stop["lap"] < frame["lap"]
            frame["previousPlans"] = {**self.last, "plans": [
                {**row, "codexExpired":True} if missed(row) else row for row in rows]}


def exit_passage(passage, codes, live):
    if passage is None:
        return None
    rank, ahead, behind, front_ms, rear_ms, waiting = passage
    return {"position":rank, "before":codes.get(ahead), "after":codes.get(behind),
            "aheadGapMs":front_ms, "behindGapMs":rear_ms, "waiting":bool(live and waiting)}


def pit_comparisons(raw):
    saved = {entry: (lap, rank, actual, entry, exit_ms)
             for lap, rank, actual, entry, exit_ms in raw.get("pitComparisons", [])}
    service = {at: {**({"serviceMs": ms} if ms else {}), **({"wingRepair": True} if wing else {}),
                    **({"penalty": True} if penalty else {})} for at,ms,wing,penalty in raw.get("pitService", [])}
    for entry, work in raw.get("pitWork", {}).items():
        service.setdefault(entry, {}).update(work)
    for entry, pair in raw.get("recordedScenarios", {}).items():
        service.setdefault(entry, {})["recordedScenarios"] = pair
    visits = raw.get("replayedVisits", [])
    results = []
    for lap, rank, actual, entry, exit_ms in visits:
        indexed = saved.pop(entry, None)
        # Early recorders split one continuous visit during a pause. The
        # recomputed entry must stay attached to its own physical exit.
        results.append({"lap": lap, "predicted": indexed[1] if indexed else None,
                        "recalculated": rank, "actual": actual, "entryMs": entry,
                        "exitMs": exit_ms, **service.get(entry, {})})
    for lap, rank, actual, entry, exit_ms in saved.values():
        if rank is None and any(v[3] < entry and (v[4] is None or entry <= v[4]) for v in visits):
            continue
        results.append({"lap": lap, "predicted": rank, "actual": actual, "entryMs": entry,
                        "exitMs": exit_ms, **service.get(entry, {})})
    return sorted(results, key=lambda row: row["entryMs"])


def race_operations(raw, rows, me, frame, planned_stops=None):
    lap = me["lap"]
    def gap(position, source):
        rival = next((r for r in rows if r["position"] == position and r["result"] == 2), None)
        if rival and rival["lap"] == lap and not rival["pit"] and source.get("intervalValid", True):
            ms = source.get("intervalMs")
            return ms if ms and ms > 0 else None
        return None
    behind = next((c for c in rows if c["position"] == me["position"] + 1), {})
    damage = raw.get("damagePercent") or {}
    services = raw.get("serviceForecast")
    forecast = frame.get("forecast") or {}
    if planned_stops is None:
        planned_stops = next((p["stops"] for p in forecast.get("plans", ())
                              if p["id"] == forecast.get("recommended")), [])
    blocked = pit_laps(raw, me) | set(me.get("slowLaps", ()))
    times = [ms for n, (ms, _, valid) in enumerate(me.get("history", ()), 1)
             if lap-5 <= n < lap and n not in blocked and valid & 1 and 30000 <= ms <= 600000]
    wing = None
    if len(times) >= 3 and services and damage:
        wing = (max(damage.get("frontLeft",0), damage.get("frontRight",0)),
                times[-1]-round(median(times[:-1])), services[1][1]-services[0][1])
    available = frame["availableTyres"] or []
    suitable = (("M","H","S"), ("I",), ("W",))[surface_for(raw["weather"])]
    restart_tyre = next((t for t in suitable if t in available), None) if raw["weather"] < 6 else None
    mates = [c for c in rows if c != me and me.get("teamKey") is not None and c.get("teamKey") == me["teamKey"]]
    mate_tyre = current_tyre(mates[0])[0] if len(mates)==1 else None
    # SCAR event detail contains safety-car type and event type. 2 = returned.
    last_sc = next((e for e in raw.get("events", ()) if e[1] == "SCAR"), None)
    restart = bool(last_sc and last_sc[3] == lap and len(last_sc)>4 and list(last_sc[4])[1:2] == [2])
    exits = forecast.get("tyreExits") or []
    routine_loss = exits[0]["lossMs"] if exits else (
        (services[0][1] if services else frame["pitLossMs"]) +
        (1000 * me.get("penalties",(0,0,0))[0] if me.get("servePenalty") else 0))
    fuel = (frame.get("fuelProjection") or {}).get("fuelBalanceLaps")
    if fuel is None:
        fuel = me.get("fuelMarginLaps", frame.get("practiceHighBurnMarginLaps", frame.get("practiceFuelMarginLaps")))
    advice = dict(f125_core.race_operations({"flag": frame["flag"], "grid": frame["mode"]=="grid",
                "position": me["position"], "left": max(0, raw["totalLaps"]-max(lap, planned_stops[0]["lap"])) if planned_stops else 0, "fuel": fuel,
                "energy": me.get("energyMJ"), "ahead": gap(me["position"]-1,me), "behind": gap(me["position"]+1,behind),
                "penalties": me.get("penalties",(0,0,0)), "pit_ms": routine_loss, "wing": wing, "restart": restart,
                "restart_tyre": restart_tyre, "teammate_tyre": mate_tyre if any(t in suitable and t != mate_tyre for t in available) else None}))
    if exits and exits[0]["position"] != 1:
        advice.pop("free_stop", None)
    return advice


def ddu_strategy_phase(raw):
    if raw.get("sessionType") not in (15,16,17,19,20) or raw.get("spectating") or raw.get("handoff"):
        return None
    # Native events are newest first and scoped to the current timing branch.
    event = next((e for e in raw.get("events", ()) if e[1] in ("LGOT","RDFL","SEND","SSTA")), None)
    control = event[1] if event else None
    car = next((c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), None)
    if control == "SEND" or (car and car.get("result") in (3,4,5,6,7)):
        return None
    if not car:
        if not raw.get("cars") and raw.get("gridRaceDistance") and control in (None, "SSTA") and not raw.get("timingFrame"):
            return "grid"
        return None
    if car.get("flag") == 4:
        return "red"
    if control == "RDFL":
        # A running clock on a later lap also clears an old red if lights-out was lost.
        resumed = car["lap"] > event[3] and (car.get("currentMs") or 0) > 0 and (car.get("speed") or 0) > 0
        return None if resumed else "red"
    if control == "LGOT" or car["lap"] > 1 or raw.get("safety") in (1,2):
        return None
    if (car["lap"] == 0 or raw.get("safety") == 3 or
            (car.get("speed") == 0 and car.get("currentMs") == 0 and (control == "SSTA" or car.get("lastMs") == 0)
             and car.get("driverStatus") == 4 and not car.get("pit"))):
        return "grid"
    return None


def live_frame(raw, stops=(), pit_ms=20000, proposal=None, *, accepted_plan=None, audit_horizons=None, defer_policy=False, directions=False, automatic=False, practice_factors=None, practice_fuel=None, practice_rates=None, practice_fuel_sd=0, practice_profiles=None, shared=None, review_needed=None):
    pit_ms = raw.get("pitLossMs", pit_ms)
    rows = sorted(raw.get("cars", []), key=lambda c: c["position"])
    if not rows:
        return None
    codes = driver_codes(rows)
    rows = [dict(r, code=codes[r["slot"]]) for r in rows]
    me = next((r for r in rows if r["slot"] == raw["player"]), None)
    player = rows.index(me) if me and not raw["spectating"] else -1
    cars = [car_row(raw, c, c["code"]) for c in rows]
    colour_sectors(cars)
    weather = raw["weather"]
    wet = surface_for(weather)
    rain = RAIN[weather] if weather < len(RAIN) else "Unknown"
    flag = {1:"SC",2:"VSC",3:"FORMATION"}.get(raw["safety"], "YELLOW" if raw["yellow"] else "TRACK CLEAR")
    if me and me.get("flag") in (3,4):
        flag = "RED" if me["flag"] == 4 else ("YELLOW" if not raw["safety"] else flag)
    lap = me["lap"] if player >= 0 else rows[0]["lap"]
    setup_phase = ddu_strategy_phase(raw)
    on_grid = setup_phase == "grid" or bool(me and raw["sessionType"] in (15,16,17,19,20) and lap == 1
                   and me.get("speed") == 0 and me.get("currentMs") == 0 and me.get("lastMs") == 0
                   and me.get("driverStatus") == 4 and not me["pit"]
                   and not any(e[1]=="LGOT" for e in raw["events"]))
    mode = "dnf" if me and me["result"] in (4,5,6,7) else "grid" if lap == 0 or on_grid or flag=="FORMATION" else "race"
    race = raw["sessionType"] in (15,16,17,19,20)
    if not race:
        best = min((c["bestMs"] for c in cars if c["bestMs"]), default=0)
        for i, c in enumerate(cars):
            c["gapMs"] = c["bestMs"]-best if c["bestMs"] and best else None
            prior = cars[i-1]["bestMs"] if i else 0
            c["intervalMs"] = c["bestMs"]-prior if c["bestMs"] and prior and c["bestMs"]>=prior else None
            c["change"] = None
    can_plan = bool(player >= 0 and me and me["result"] == 2 and race and mode == "race" and raw["totalLaps"]>lap
                    and raw["totalLaps"]>1 and cars[player]["tyre"] and flag != "RED")
    history = me.get("history", []) if me else []
    session = str(raw["uid"])+"/"+str(raw["epoch"])
    events = race_events(raw, codes, session)
    pace_ok = bool(player >= 0 and flag!="RED" and race and lap>0 and mode=="race")
    chase_avg, defend_avg = raw.get("lapBattles",(None,None))
    chase, defend = raw.get("gapTrends", (None, None))
    frame = {"source":"Live","session":session,"mode":mode,"lap":lap,"totalLaps":raw["totalLaps"], "isRace":race,"timeLeft":raw["timeLeft"],
            "raceFinished":bool(me and me["result"] in (3,4,5,6,7)), "dduStrategyPhase":setup_phase,
            "damagePercent":raw.get("damagePercent") if player >= 0 else None,
            "damageFrame":raw.get("damageFrame") if player >= 0 else None,
            "trackId":raw["track"],"sessionName":"Sprint" if race_kind(raw)=="sprint" else SESSION[raw["sessionType"]] if raw["sessionType"]<len(SESSION) else "Unknown",
            "cars":cars,"player":player,"events":events,"flag":flag,"marshalZones":raw.get("marshalZones", []),
            "serviceForecast":raw.get("serviceForecast"),"serviceAverages":raw.get("serviceAverages"),
            "serviceTimes":raw.get("serviceTimes"),
            "boxNowPosition":raw.get("boxNowPosition"),"lastRejoin":raw.get("lastRejoin"),
            "pitLossMs":pit_ms,"gamePitPriorMs":raw.get("gamePitPriorMs"),"pitLossSamples":raw.get("pitLossSamples", 0),
            "neutralPitLoss":raw.get("neutralPitLoss"),
            "pitComparisons":pit_comparisons(raw),
            "lastPitExit":exit_passage(next(reversed(raw.get("exitPassages", {}).values()), None),
                                       codes, live=bool(me and me["result"] == 2)),
            "observedStints":[{"lap":end+1,"tyre":COMPOUNDS[new]} for (end,_),(_,new) in pairwise(me.get("stints",())) if end<255 and new in COMPOUNDS] if me else [],
            "canPlan":can_plan,"paused":raw["paused"],"scene":"",
            "paceHistory":[(i,ms,"Valid" if v&1 else "Invalid") for i,(ms,_,v) in enumerate(history,1) if ms and i<lap][-5:],
            "gamePitWindow":raw.get("gamePitWindow"), "gameRejoin":raw.get("gameRejoin"),
            "availableTyres":list(dict.fromkeys(s[0] for s in available_sets(me))) if me and me.get("tyreSets") else None,
            "fittedLife":fitted[3] if me and (fitted := fitted_set(me)) else None,
            "weather":{"rain":rain,"surface":("Dry","Damp","Standing water")[wet] if weather<6 else "Unknown",
                       "condition":("Wet" if wet else "Dry") if weather<6 else "Unknown",
                       "approximate":raw.get("forecastApproximate"),"trackTemp":raw.get("trackTemp"),"airTemp":raw.get("airTemp"),
                       "outlook":[{"minutes":n,"rain":RAIN[w],"chance":pct} for n,w,pct in raw.get("weatherOutlook",[]) if n>0]},
            "lapAnalysis":{"chase":displayed_battle(rows[player-1],me,chase_avg) if pace_ok and player else None,
                           "defend":displayed_battle(me,rows[player+1],defend_avg) if pace_ok and player+1<len(rows) else None},
            "forecast":None, "forecastWait":None,"analysis":{"chase":live_pace(rows[player-1],me,chase,raw) if pace_ok and player else None,
                "defend":live_pace(me,rows[player+1],defend,raw) if pace_ok and player+1<len(rows) else None}}
    if directions and race and mode in ("grid","race"):
        if mode == "grid":
            frame["canPlan"] = False
        frame["directionMode"] = True
        frame["activeDirection"] = (accepted_plan.evidence or {}).get("direction") if accepted_plan else None
        if automatic:
            frame["automaticStrategy"] = True
            stints = (me or {}).get("stints", ())
            frame["stintHistoryReady"] = bool(
                player >= 0 and stints and stints[-1][0] == 255 and stints[-1][1] in COMPOUNDS
                and COMPOUNDS[stints[-1][1]] == cars[player]["tyre"]
                and not service_pending(cars[player], len(frame["observedStints"]))
            )
            frame["wearObserved"] = bool(me and "completedWear" in me)
            frame["measuredWearLife"] = measured_wear_life(me, cars[player]["phase"] or 0) if player >= 0 else None
            if frame["measuredWearLife"] is not None and frame["fittedLife"] is not None:
                frame["fittedLife"] = min(frame["fittedLife"], frame["measuredWearLife"])
    if race and mode == "race" and player >= 0 and 1 <= lap <= raw["totalLaps"] and raw.get("weather") in range(6):
        frame["fuelProjection"] = race_fuel(raw, me, lap, practice_profiles or {})
    if practice_fuel and race and mode == "race" and player >= 0 and me.get("fuelKg") is not None:
        distance_left = raw["totalLaps"] - max(1, lap) + 1 - (cars[player]["phase"] or 0)
        frame["practiceFuelMarginLaps"] = me["fuelKg"] / practice_fuel - distance_left
        frame["practiceHighBurnMarginLaps"] = me["fuelKg"] / (practice_fuel + practice_fuel_sd) - distance_left
    if practice_factors and race and me and me.get("tyreSets"):
        # Scale the game's remaining set-life estimate only for the tested
        # compound. Current-stint wear observations supersede the FP factor.
        measured = measured_wear_life(me, cars[player]["phase"] or 0) if player >= 0 else None
        projected = [(code, wear, available,
                      int(life / practice_factors[code]) if code in practice_factors and (not fitted or measured is None) else life,
                      delta, fitted) for code, wear, available, life, delta, fitted in me["tyreSets"]]
        model_car = {**me, "tyreSets": projected}
        rows = [model_car if row is me else row for row in rows]
        me = model_car
        if measured is None and (fitted := fitted_set(me)):
            frame["fittedLife"] = fitted[3]
            if fitted[0] in practice_factors:
                frame["practiceAdjustedLife"] = True
    if practice_rates and race and me:
        measured = measured_wear_life(me, cars[player]["phase"] or 0)
        projected = []
        for code, wear, available, life, delta, fitted in me.get("tyreSets", ()):
            metric = practice_rates.get(COMPOUNDS.get(code), {})
            if metric.get("wearLaps", 0) >= 2 and (not fitted or measured is None):
                wheels = (me.get("wheelWear") if fitted else None) or [wear] * 4
                phase = (cars[player]["phase"] or 0) if fitted else 0
                original = life
                life = set_life(metric,wear,life,wheels,phase)
                if fitted and life is not None:
                    frame["fittedLife"] = life
                    if life != original:
                        frame["practiceAdjustedLife"] = True
            projected.append((code, wear, available, life, delta, fitted))
        model_car = {**me, "tyreSets": projected, "practiceRates": practice_rates}
        rows = [model_car if row is me else row for row in rows]
        me = model_car
    future = remaining_stops(frame,accepted_plan) if accepted_plan and can_plan else None
    if shared is not None and automatic:
        frame["forecast"] = shared.get("forecast")
        frame["forecastWait"] = shared.get("forecastWait")
    elif can_plan and mode=="race" and weather<6:
        committed = [(max(lap,s["lap"]),s["tyre"]) for s in future] if future is not None else None
        args = (raw, rows, me, wet, stops, pit_ms, proposal, committed, audit_horizons,
                directions, frame["fittedLife"] if automatic else None)
        explore = automatic and review_needed is None and not raw.get("paused")
        frame["forecast"], frame["forecastWait"] = forecast(*args, explore=explore)
        if (automatic and review_needed is not None and not raw.get("paused")
                and frame["forecast"] and review_needed(frame)):
            # Review triggers depend on the priced neutral exit pack and
            # crossover evidence. Reprice once with the same immutable inputs.
            frame["forecast"], frame["forecastWait"] = forecast(*args, explore=True)
        priced = frame["forecast"] or {}
        if (future is not None and all(s["lap"] >= lap for s in future)
                and priced.get("acceptedAvailable") and "acceptedMs" in priced):
            frame["acceptedFinishPosition"] = f125_core.compare_attack(
                priced["acceptedMs"], priced["rankBoundaries"], []
            )["holdRanks"][2]
        if (accepted_plan or automatic) and frame["forecast"]:
            rules = raw.get("strategyRules") or ()
            frame["strategyError"] = (session_uncertainty(raw, me, rows, lap) if len(rules) > 1 and rules[1] in (27, 79)
                                      else error_profile(raw, lap))
            if automatic and not (len(rules)>1 and rules[1] in (27,79)):
                errors=frame["strategyError"]
                local=session_uncertainty(raw,me,rows,lap)
                for prefix in ("pace","exit"):
                    if errors.get(prefix+"Ms") is None:
                        for field in ("Ms","Tail","Scope","Samples"):
                            errors[prefix+field]=local.get(prefix+field)
                        if prefix=="pace":
                            errors.update(unitPaceMs=local["unitPaceMs"],unitTailMs=local["unitTailMs"])
    if me and player>=0 and race and mode == "race" and me["result"]==2 and not me["pit"] and not raw.get("paused"):
        frame["raceAdvice"] = race_operations(raw, rows, me, frame, future)
    if not defer_policy:
        apply_strategy(frame,accepted_plan)
    return frame

