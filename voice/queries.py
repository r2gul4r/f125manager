"""Local radio commands and spoken telemetry readbacks."""

import re


def radio_words(question):
    return " ".join(re.findall(r"[\w']+", question.casefold().replace("’", "'")))


def spoken_traffic_question(transcript):
    # Only repair complete short calls. A pit qualifier changes which car is wanted.
    return {"driver in behind": "driver behind", "driver behind me": "driver behind",
            "driver in front of me": "driver in front", "drive in front": "driver in front"}.get(
                radio_words(transcript), transcript)


def requested_plan(question):
    """Recognise an explicit choice, including short radio calls. A bare plan is a readback."""
    words = radio_words(question)
    # Whisper sometimes repeats a short command within the same transmission.
    repeated = re.fullmatch(r"(set (?:plan|plane) [abc])(?: \1)+", words)
    if repeated:
        words = repeated[1]
    ordered = re.fullmatch(r"(?:set|select) plan [abc](?: then (?:(?:set|select) plan )?([abc]))+", words)
    if ordered:
        return ordered[1].upper()
    switch = re.fullmatch(r"(?:switch|change|go) (?:from )?plan [abc] to (?:plan )?([abc])", words)
    if switch:
        return switch[1].upper()
    if words == "set plane 8":
        return "A"
    match = re.fullmatch(
        r"(?:please )?(?:(?:set|select|confirm|choose|use|switch to|go with|go to|"
        r"let's (?:use|go with|go to)|i (?:choose|want|want to select)) (?:plan|plane) |"
        r"(?:set|select|confirm) )([abc]|alpha|bravo|charlie|bee|see|sea)(?: please)?", words)
    if match:
        return {"alpha":"A", "bravo":"B", "charlie":"C", "bee":"B", "see":"C", "sea":"C"}.get(match[1], match[1].upper())
    match = re.fullmatch(r"(?:플랜|플렌|plan)(?:(?:[abc]|에이|비|씨|시)에서(?:플랜)?)?([abc]|에이|비|씨|시)(?:(?:으?로)?(?:가자|가|해줘|가줘|바꿔줘?|변경해줘?)|(?:를|을)?(?:선택|확정|적용)(?:해줘|해|할게)?)",
                         words.replace(" ", ""))
    if match:
        return {"에이":"A", "비":"B", "씨":"C", "시":"C"}.get(match[1], match[1].upper())
    return None


def unclear_plan_request(question):
    # An incomplete or conflicting command needs a new letter from the driver.
    return bool(re.fullmatch(r"(?:set|select|confirm|switch to) (?:plans?|plane)"
                             r"(?: (?:[a-z]|or|set|select|confirm|plans?|plane))*", radio_words(question)))


def compared_plans(question):
    # Only a complete named choice. Leave time-delta and what-if questions
    # to the conversational route with their original wording.
    words = radio_words(question)
    pair = re.fullmatch(r"(?:is )?plan ([abc]) (?:better|faster) than (?:plan )?([abc])", words)
    if pair:
        return tuple(x.upper() for x in pair.groups())
    if not words.startswith(("which ", "plan ", "plans ")):
        return ()
    match = re.fullmatch(r"(?:(?:which (?:one |plan )?is (?:the )?(?:best|better)|which is faster) )?"
                         r"(?:plan |plans )?([abc]) (?:or |and |versus |vs )?(?:plan )?([abc])"
                         r"(?: (?:or |and )?(?:plan )?([abc]))?", words)
    return tuple(dict.fromkeys(x.upper() for x in match.groups() if x)) if match else ()


def quick_topic(question):
    words = radio_words(question)
    if re.fullmatch(r"(?:so )?(?:when is|when's) (?:(?:the|our|my) )?(?:next )?pit(?: in| ?stop)(?: laps?)?", words):
        return "next_stop"
    if words in {"pit in", "pit stop", "pitstop", "is pit stop", "please please stop"}:
        return "clarify_stop"
    if compared_plans(question):
        return "recommendation"
    if re.fullmatch(r"(?:(?:drive|driver|car) (?:in front|ahead)|who(?:'s| is) (?:in front|ahead)) "
                    r"(?:when|if) (?:we|i) (?:pit(?: in)?|box)(?: (?:now|this lap))?", words):
        return "exit_ahead"
    for direction, terms in (
        ("exit_ahead", ("피트하면 앞차 누구야", "피트 나가면 앞차 누구야", "피트인하면 앞차 누구야",
                        "드라이버 인 프론트 웬 위 피트인", "드라이버 인 프론트 웬 위 박스")),
        ("condition", ("tire state", "tyre state", "tire status", "tyre status",
                       "tire condition", "tyre condition", "how are my tyres", "how are my tires",
                       "타이어 상태", "타이어 컨디션", "타이어 상태 어때", "타이어 상태 알려줘")),
        ("wear", ("tire wear", "tyre wear", "peak wear", "tyre wear percentage", "타이어 마모율", "최대 마모율")),
        ("weather", ("weather", "weather report", "weather update", "weather forecast", "날씨", "날씨 어때", "비 올까")),
        ("next_stop", ("next stop", "when do we box", "when are we boxing", "when are we pitting", "피트 언제", "몇 랩에 들어가")),
        ("recommendation", ("should i pit", "should i box", "should i stay out", "box or stay out", "피트 갈까", "버틸까", "지금 피트 갈까", "which plan is best", "which plan is better", "what's the best plan",
                            "what is the best plan", "what is your recommended plan", "which plan do you recommend",
                            "어떤 플랜이 더 좋아", "어떤 플랜이 더 좋냐", "추천 플랜", "플랜 추천해줘")),
        ("rejoin", ("pit exit position", "box now position", "where would i rejoin if i box now", "지금 피트 들어가면 몇 등")),
        ("flag", ("track status", "flag status", "트랙 상황", "깃발 상태")),
        ("chase", ("am i catching the car ahead", "am i catching him", "pace to car ahead", "앞차 페이스", "앞차 따라잡고 있어")),
        ("defend", ("is the car behind catching me", "pace to car behind", "뒤차 페이스", "뒤차가 따라오고 있어")),
        ("pit_reason", ("why pit now", "why are we pitting", "why box this lap", "why do i need to pit",
                        "왜 지금 피트 들어가야 해", "왜 피트 들어가야 해", "왜 피트 들어가야 돼",
                        "왜 이번 랩에 들어가", "피트 들어가는 이유가 뭐야")),
        ("selected", ("my selected plan", "what's my selected strategy and when is the next stop",
                      "what plan did i select", "what's my selected plan", "what's our current strategy",
                      "what's our plan", "what's the plan", "what is our plan", "what's our strategy",
                      "우리 플랜", "우리 플랜 뭐야", "우리 플랜은 뭐야", "우리 전략 뭐야", "우리 전략 알려줘",
                      "내가 선택한 플랜", "내가 고른 플랜 뭐야", "내가 선택한 플랜 뭐야", "내 플랜 알려줘", "현재 내 전략")),
        ("damage", ("damage report", "car damage", "what's my damage", "차량 손상", "차량 손상 알려줘", "손상 상태 알려줘")),
        ("position", ("my position", "what position am i in", "what's my position", "나 몇 등이야", "나 몇등이야", "내 순위", "지금 내 순위는")),
        ("lap", ("what lap are we on", "what lap am i on", "current lap", "지금 몇 랩이야", "지금 몇랩이야", "현재 랩")),
        ("tyres", ("tyre age", "tire age", "what tyres am i on", "what tires am i on", "what tyre am i on",
                   "how old are my tyres", "how old are my tires", "지금 무슨 타이어야", "내 타이어 몇 랩 썼어",
                   "내 타이어 몇 랩 탔어", "지금 내 타이어 종류와 사용 랩 수를 알려줘")),
        ("ahead", ("driver in front", "driver ahead", "gap ahead", "gap to car ahead",
                   "who's in front", "who's ahead", "who is ahead", "who's in front of me", "who is in front of me",
                   "앞차", "앞차 누구야", "앞에 누구", "앞에 누구야", "내 앞에 누구야", "앞에 누가 있어", "앞에 누구 있어", "앞차랑 몇 초 차이야")),
        ("behind", ("driver behind", "gap behind", "gap to car behind", "who's behind",
                    "who is behind me", "뒷차", "뒤차", "뒤에 누구야", "내 뒤에 누구야", "뒤에 누가 있어", "뒷차랑 몇 초 차이야")),
    ):
        if any(words in (term, f"{term} {term}") for term in terms):
            return direction
    match = re.fullmatch(r"(?:(?:what's|what is|read|tell me) )?plan ([abc])", words)
    if match:
        return match[1].upper()
    match = re.fullmatch(r"(?:플랜|플렌|플랜스|plan)([abc]|에이|비|비이|씨|시)(?:(?:가|는|은)?(?:뭐야|뭔데|알려줘|읽어줘))?",
                         words.replace(" ", ""))
    if match:
        return {"에이":"A","비":"B","비이":"B","씨":"C","시":"C"}.get(match[1], match[1].upper())
    return None


COMPOUND = {"S":"soft", "M":"medium", "H":"hard", "I":"intermediate", "W":"wet"}
WHEELS = ("rear left", "rear right", "front left", "front right")


def unavailable_plan(frame, label):
    if frame.get("forecastWait") == "Waiting for timing gaps":
        return f"Plan {label} is unavailable. I'm waiting for fresh timing gaps."
    return f"Plan {label} is unavailable."


def exit_ahead_call(question, raw, frame):
    car = frame["cars"][frame["player"]]
    if not frame.get("isRace") or frame.get("raceFinished") or car.get("pit") or car.get("retired"):
        return "We don't have a pit exit estimate yet."
    lap = frame["lap"]
    at = lap
    if not radio_words(question).endswith((" now", " this lap")):
        stops, _, _ = unserved_stops(frame, frame.get("plan") or {})
        at = next((s["lap"] for s in stops if s["lap"] >= lap), lap)
    exits = (frame.get("forecast") or {}).get("tyreExits") or []
    if at - lap >= len(exits):
        return "We don't have a pit exit estimate yet."
    row = exits[at - lap]
    when = "this lap" if at == lap else f"on lap {at}"
    if not row.get("before"):
        return (f"If we box {when}, we expect to rejoin in the lead." if row.get("position") == 1
                else "We don't know who would be ahead at pit exit yet.")
    code = row["before"]
    rival = next((c for c in frame["cars"] if c["code"] == code), {})
    entry = next((c for c in raw["cars"] if c["position"] == rival.get("position")), {})
    name = entry.get("name") or code
    name = name if name.isascii() else code
    if other := row.get("crossoverPosition"):
        return (f"If the undecided runners stay out, P{row['position']} behind {name.title() if name.isupper() else name}. "
                f"If they all switch for the conditions, P{other}.")
    return f"If we box {when}, we expect to rejoin in P{row['position']} behind {name.title() if name.isupper() else name}."


def wheel_wear(car):
    wear = car.get("wheelWear")
    if wear and len(wear) == len(WHEELS) and all(isinstance(v, (int, float)) and 0 <= v <= 100 for v in wear):
        return dict(zip(WHEELS, wear, strict=True))
    return {}


def unserved_stops(frame, plan):
    car = frame["cars"][frame["player"]]
    lap = frame["lap"]
    visits = frame.get("pitComparisons") or []
    active = next((p["lap"] for p in reversed(visits) if p.get("exitMs") is None), lap) if car.get("pit") else None
    served = {(s["lap"],s["tyre"]) for s in frame.get("observedStints", ())}
    # The stint packet may trail the pit exit. Only a measured tyre change is evidence.
    last_exit = next((p for p in reversed(visits) if p.get("exitMs") is not None), None)
    if last_exit and last_exit.get("tyreChanged") and active is None:
        served.add((last_exit["lap"],car.get("tyre")))
    stops = [s for s in plan.get("stops", ()) if (s["lap"],s["tyre"]) not in served]
    return stops, active, last_exit


def earlier_stop_advice(frame, life, fallback):
    forecast = frame.get("forecast") or {}
    best = next((p for p in forecast.get("plans", ()) if p["id"] == forecast.get("recommended")), None)
    if not best or best.get("codexExpired") or best.get("tyreIssues") or not best.get("stops"):
        return fallback
    at = best["stops"][0]["lap"]
    if frame["lap"] <= at <= frame["lap"] + life:
        return f"I'd take Plan {best['id']} and box on lap {at}."
    return fallback


def tyre_advice(frame):
    car = frame["cars"][frame["player"]]
    if (not frame.get("isRace") or frame.get("mode") != "race" or frame.get("raceFinished")
            or car.get("retired") or car.get("pit") or frame.get("flag") == "RED"):
        return ""
    life = frame.get("fittedLife")
    if type(life) is not int or life < 0:
        return ""
    lap = frame["lap"]
    plan = frame.get("plan") or {}
    stops, _, _ = unserved_stops(frame, plan)
    stop = next((s for s in stops if s["lap"] >= lap), None)
    if stop and stop["lap"] == lap:
        return plan_call(frame, next_only=True)
    if lap == frame.get("totalLaps"):
        return "Look after this set to the flag."
    if life == 0:
        return "We're at the estimated limit. " + earlier_stop_advice(frame, life, "Let's review the pit plan.")
    if stop:
        needed = stop["lap"] - lap
        if life < needed:
            return f"We may not reach lap {stop['lap']}. " + earlier_stop_advice(frame, life, "I'd bring the stop forward.")
        if life == needed:
            return f"Look after the tyres to make our lap {stop['lap']} stop."
        return f"We should make our lap {stop['lap']} stop."
    remaining = frame.get("totalLaps", 0) - lap + 1
    if remaining > 0 and life >= remaining:
        return "These should go to the flag."
    if (frame.get("selectedPlan") or plan.get("stops")) and not stops and remaining > 0:
        return "We may not reach the flag. " + earlier_stop_advice(frame, life, "I'd plan another stop.")
    if stops:
        return "We've passed the planned stop. Let's review the strategy."
    if life == 1:
        return "About one lap left on this set. " + earlier_stop_advice(frame, life, "I'd plan a stop.")
    return f"Look after this set, we expect about {life} more laps."


def tyre_condition(frame):
    car = frame["cars"][frame["player"]]
    compound = COMPOUND.get(car.get("tyre"))
    subject = f"Your {compound}s are" if compound else "This set is"
    age = car.get("age")
    if type(age) is int and age >= 0:
        approx = "about " if car.get("stintAge") else ""
        unit = "lap" if age == 1 else "laps"
        age_call = f"{subject} {approx}{age} {unit} old."
    else:
        age_call = "Tyre age is unavailable."
    wear = wheel_wear(car)
    if wear:
        corner = max(wear, key=wear.__getitem__)
        highest = wear[corner]
        tied = sum(value == highest for value in wear.values())
        rank = "joint highest" if tied > 1 else "highest"
        wear_call = f"The {corner} is {rank} at {highest:.0f} percent."
        if tied == len(wear):
            wear_call = f"All four are at {highest:.0f} percent."
    else:
        wear_call = "Current tyre wear is unavailable."
    return " ".join(part for part in (age_call, wear_call, tyre_advice(frame)) if part)


def weather_call(weather):
    conditions = {"Clear":"dry", "Light cloud":"dry", "Overcast":"dry", "Light rain":"light rain",
                  "Heavy rain":"heavy rain", "Storm":"storm conditions"}
    now = conditions.get(weather.get("rain"))
    outlook = sorted((s["minutes"], conditions[s["rain"]]) for s in weather.get("outlook", ())
                     if s["minutes"] > 0 and s["rain"] in conditions)
    if not now:
        return "Current weather is unavailable."
    current = {"dry":"It's dry at the moment.", "light rain":"We've got light rain now.",
               "heavy rain":"We've got heavy rain now.", "storm conditions":"We're in storm conditions."}[now]
    if not outlook:
        return current + " No forecast update."
    lead = "We could see" if weather.get("approximate") else "We're expecting"
    for minutes, expected in outlook:
        if expected != now:
            change = "dry weather" if expected == "dry" else expected
            unit = "minute" if minutes == 1 else "minutes"
            return f"{current} {lead} {change} in about {minutes} {unit}."
    horizon = outlook[-1][0]
    wording = {1:"the next minute", 60:"the next hour"}.get(horizon, f"the next {horizon} minutes")
    if now == "dry":
        forecast = "looks dry" if weather.get("approximate") else "is expected to stay dry"
        return f"The weather {forecast} for {wording}."
    return f"{current} That looks set to continue for {wording}."


def traffic_pace(frame, topic):
    if not frame.get("isRace"):
        return "No race pace comparison."
    battle = (frame.get("lapAnalysis") or {}).get(topic)
    side = "ahead" if topic == "chase" else "behind"
    if not battle or not battle.get("sampleLaps"):
        return f"No comparable lap times to the car {side} yet."
    delta = battle["deltaMs"] * (1 if topic == "chase" else -1)
    count = battle["sampleLaps"]
    window = "on the last comparable lap" if count == 1 else f"over the last {count} comparable laps"
    if round(abs(delta) / 1000, 1) == 0:
        return f"You matched the car {side} {window}."
    relative = "quicker" if delta > 0 else "slower"
    units = "seconds" if count == 1 else "seconds a lap"
    return f"You were {abs(delta) / 1000:.1f} {units} {relative} than the car {side} {window}."


def pit_reading(frame, kind):
    """Read an explicitly requested measurement independently of the stop trigger."""
    if kind == "scheduleWear":
        wear = wheel_wear(frame["cars"][frame["player"]])
        if wear:
            return f"Peak measured tyre wear is {max(wear.values()):.1f} percent."
        return "Current tyre wear is unavailable."
    laps = (frame.get("forecast") or {}).get("playerPaceLaps") or []
    if not laps:
        return "No clean lap time for this stint."
    lap, ms = laps[-1]
    if len(laps) == 1:
        return f"Lap {lap} was {ms / 1000:.3f} seconds."
    previous, prev_ms = laps[-2]
    delta = ms - prev_ms
    if delta == 0:
        return f"Laps {previous} and {lap} were both {ms / 1000:.3f} seconds."
    direction = "slower" if delta > 0 else "quicker"
    return f"Lap {lap} was {abs(delta) / 1000:.3f} seconds {direction} than lap {previous}."


def plan_call(frame, topic="selected", *, reason_only=False, next_only=False):
    """Describe the confirmed schedule or a named alternative at this telemetry frame."""
    car = frame["cars"][frame["player"]]
    fitted = COMPOUND.get(car.get("tyre"))
    selected = topic == "selected" or topic == frame.get("selectedPlan")
    label = frame.get("selectedPlan") if selected else topic
    if selected:
        plan = frame.get("plan") or {}
        if not label and not plan.get("stops"):
            return "No plan selected."
    else:
        plan = next((p for p in (frame.get("forecast") or {}).get("plans", ()) if p["id"] == topic), None)
        if not plan or plan.get("codexExpired"):
            return unavailable_plan(frame, topic)
    prefix = f"Plan {label}." if label else "Your selected strategy."
    if not frame.get("isRace") or frame.get("raceFinished") or car.get("retired"):
        return prefix + " No active race pit call."
    lap = frame["lap"]
    stops, active, last_exit = unserved_stops(frame, plan)
    if selected and active is None and last_exit and last_exit["lap"] == lap and any(s["lap"] == lap for s in stops):
        tyre_report = f" on {fitted}s" if fitted else ""
        return prefix + f" You've just left the pits{tyre_report}. The planned tyre change is unconfirmed."
    remaining = [s for s in stops if s["lap"] >= lap or s["lap"] == active]
    current = f"You're on {fitted}s" if fitted else "Current tyre unknown"
    if reason_only:
        source = f"Plan {label}" if label else "Your confirmed plan"
        if active is not None:
            return "You're already in the pits."
        if frame.get("flag") == "RED" or frame.get("mode") == "grid":
            return "No active pit call. " + ("Race stopped." if frame.get("flag") == "RED" else "Awaiting the start.")
        if not remaining:
            return (f"The stop in {source} is past due." if stops else f"{source} has no further stops scheduled.")
        stop = remaining[0]
        compound = COMPOUND.get(stop["tyre"])
        fit = f" for {compound}s" if compound else ""
        return f"It's the scheduled lap {stop['lap']} stop{fit} in {source}." if label else f"Your scheduled stop is lap {stop['lap']}{fit}."
    if any(s["tyre"] not in COMPOUND for s in remaining):
        return prefix + f" {current}. Planned compound unavailable."
    if remaining:
        schedule = ", then ".join(
            f"{COMPOUND[s['tyre']]} at this stop" if s["lap"] == active
            else f"{COMPOUND[s['tyre']]} on lap {s['lap']}" for s in remaining
        )
        description = f"{fitted.capitalize()} to {schedule}" if fitted else f"{current}, scheduled {schedule}"
    else:
        description = current
    if active is not None:
        call = "You're in the pits." if remaining or stops else "You're in the pits, no more stops scheduled."
    elif frame.get("flag") == "RED" or frame.get("mode") == "grid":
        call = "Race stopped." if frame.get("flag") == "RED" else "Awaiting the start."
    elif not remaining:
        call = "The planned stop lap has passed." if stops else "No more scheduled stops."
    else:
        at = remaining[0]["lap"]
        when = "this lap" if at == lap else "next lap" if at == lap+1 else f"in {at-lap} laps"
        call = f"Box {when}." if selected else f"That would mean pitting {when}."
        if next_only:
            compound = COMPOUND[remaining[0]["tyre"]]
            if at > lap + 1:
                return f"Lap {at}, in {at - lap} laps, for {compound}s."
            return f"Box {when} for {compound}s."
    if next_only:
        return call
    line = f"{prefix} {description}. {call}"
    if len(line) > 240:
        short = ", ".join(f"{COMPOUND[s['tyre']]} {s['lap']}" for s in remaining)
        line = f"{prefix} {current}, pit laps: {short}. {call}"
    return line
