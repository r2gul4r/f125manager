"""Local race plans, session history and live or replay strategy frames."""
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic, time_ns

import rival_history
import strategy_conditions
import strategy_journal
import strategy_restart
import strategy_trace
from demo_strategy import Plan
from live_timing import annotate_wear, live_frame, surface_for
from pit_approach import NOTICE_MS, RADIO_DEBOUNCE_MS, PitApproach
from practice_programmes import ProgrammeStore, mode_id, season_key
from practice_sim import meeting, strategy_profiles
from strategy_calls import accepted, apply_strategy, remaining_stops, usable_direction
from weekend_chain import WeekendChain, opening


def gp_key(raw, replay):
    weekend = raw.get("weekendLink")
    if mode_id(raw) in (27, 79) and not raw.get("seasonLink"):
        weekend = None
    event = (
        f"{raw.get('seasonLink', 0)}/{weekend}" if weekend else f"session/{raw['uid']}"
    )
    return f"{'replay' if replay else 'live'}/{raw['format']}/{raw['track']}/{event}"


def lap_review_key(frame):
    tactic = (frame.get("forecast") or {}).get("tactic") or {}
    crossover = (tactic.get("tyre") if tactic.get("kind") == "weather_change"
                 and tactic.get("strong") and tactic.get("at") == frame["lap"] else None)
    fc = frame.get("forecast") or {}
    evidence = fc.get("weatherEvidence") or {}
    field_switched = (evidence.get("targetCars", 0) >= 2
                      and 2 * evidence["targetCars"] > evidence["visibleCars"])
    risk = (fc.get("acceptedAvailable") is False, bool(evidence.get("gripLoss")), field_switched)
    pack = None
    car=frame["cars"][frame["player"]]
    nearby=tuple(sorted((c.get("code",""),c.get("pitStops",0),bool(c.get("pit")))
                        for c in frame["cars"] if (c.get("pit") or c.get("pitStops"))
                        and abs(c.get("position",0)-car.get("position",0))<=2))
    if frame.get("flag") in ("SC", "VSC"):
        exits = (frame.get("forecast") or {}).get("tyreExits", ())
        pack = tuple((row["position"], len(row["trafficAhead"])) for row in exits[:2])
    return (frame["session"], frame["lap"], frame["cars"][frame["player"]].get("pitStops"),
            frame.get("flag"), frame.get("weather", {}).get("surface"),
            frame.get("measuredWearLife") == 0, crossover, risk, pack, nearby,
            strategy_conditions.review_signal(frame, tactic), frame.get("wingDamage"),frame.get("restartEvent"))


class RacePlanStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "gp-strategy.sqlite3"
        self.programmes = ProgrammeStore(self.path)
        self.chain = WeekendChain(self.path)
        self.trace = strategy_trace.Recorder(self.path)
        self.restarts = strategy_restart.RestartLedger()
        self.assessment = None
        self.opening_cache = None
        self.rules_cache = None
        self.direction_offer = None
        self._selection = None
        self.seen = {}
        self.timeline = strategy_journal.Timeline()
        self.approach = PitApproach()
        self.recovery_pending = None
        self.revision = 0
        self._closed = None
        self._retry_after = 0.0
        self.reviewed_lap = None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions(gp TEXT, uid TEXT, summary TEXT, PRIMARY KEY(gp,uid));
                CREATE TABLE IF NOT EXISTS live_plans(gp TEXT, session TEXT, plan TEXT, PRIMARY KEY(gp,session));
                CREATE TABLE IF NOT EXISTS plan_decisions(gp TEXT, uid TEXT, lap INTEGER, clock INTEGER, label TEXT, plan TEXT);
            """)
            strategy_journal.upgrade(db)

    def preceding_grid_kind(self, raw, cutoff):
        """Use the last identified session of this save/weekend before this race UID."""
        if raw.get("sessionType") != 15 or not raw.get("seasonLink") or not raw.get("weekendLink"):
            return None
        gp = gp_key(raw, False)
        with closing(sqlite3.connect(self.path)) as db:
            sessions = {int(uid): json.loads(summary).get("sessionName") for uid, summary in db.execute(
                "SELECT uid,summary FROM sessions WHERE gp=?", (gp,)) if uid.isdecimal()}
        if not sessions:
            return None
        # A UID can span several files after reconnects. Its first timestamp orders
        # the session, so later visits (or future sessions during replay) cannot leak in.
        starts = {}
        for path in self.directory.glob("[0-9]*-*"):
            stamp, _, suffix = path.name.partition("-")
            if stamp.isdecimal() and len(suffix)==16 and all(c in "0123456789abcdef" for c in suffix):
                uid = int(suffix,16)
                ms = int(stamp)//1000
                starts[uid] = min(ms, starts.get(uid,ms))
        before = min(cutoff, starts.get(int(raw["uid"]), cutoff))
        name = max(((starts[u], name) for u,name in sessions.items() if u in starts and starts[u]<before),
                   default=(0,None))[1]
        if name in ("SQ1","SQ2","SQ3","Sprint qualifying"):
            return "sprint"
        if name in ("Q1","Q2","Q3","Qualifying","One-shot qualifying"):
            return "race"
        return None

    def observe_finish(self, raw):
        if (raw.get("sessionType") not in (15,16,17,19,20) or raw.get("handoff")
                or raw.get("spectating") or not raw.get("uid")):
            return
        me = next((c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), None)
        if not me or me.get("result") != 3:
            return
        # The final history can lag the timing packet. Retry on new evidence
        # even when the lap, flag, best lap and frozen display are identical.
        total = raw.get("totalLaps",0)
        key = (raw["uid"],raw.get("epoch"),total,raw.get("seasonLink"),raw.get("weekendLink"),
               raw.get("sessionLength"),raw.get("length"),raw.get("strategyRules"),
               tuple((c["slot"],c["result"] in (2,3),c["lap"] >= total,
                      c.get("pit"),c.get("pitStops"),tuple(c.get("stints",())))
                     for c in raw["cars"] if c["slot"] != raw.get("player")))
        if self._closed == key or monotonic() < self._retry_after:
            return
        try:
            rival_history.record(self.directory,raw,time_ns()//1_000_000)
        except OSError:
            self._retry_after = monotonic()+1
            return
        self._closed=key

    def observe(self, raw, frame):
        gp = gp_key(raw, False)
        lap = frame["lap"]
        uid = str(raw["uid"])
        me = frame["cars"][frame["player"]]
        finished = bool(frame.get("raceFinished"))
        if finished:
            self.observe_finish(raw)
        signature = (frame["session"], lap, me["bestMs"], frame["flag"], finished,
                     me["position"] if finished else None)
        if self.seen.get(gp) == signature:
            return
        summary = {k: frame[k] for k in ("sessionName", "lap", "totalLaps", "flag")}
        summary.update(tyre=me["tyre"], bestLapMs=me["bestMs"], position=me["position"])
        with closing(sqlite3.connect(self.path)) as db, db:
            self.programmes.index_session(db, raw, gp)
            db.execute(
                "INSERT OR REPLACE INTO sessions VALUES(?,?,?)",
                (gp, uid, json.dumps(summary)),
            )
        self.seen[gp] = signature

    def saved_plan(self, gp, session):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT plan FROM live_plans WHERE gp=? AND session=?", (gp, session)
            ).fetchone()
        if row:
            saved = json.loads(row[0])
            return Plan(
                saved["start"], tuple((s["lap"], s["tyre"]) for s in saved["stops"]), saved.get("strategyEvidence")
            )
        return None

    def rewind(self, raw, car, target):
        gp = gp_key(raw, False)
        session = f'{raw["uid"]}/{raw["epoch"]}'
        self.trace.active_branch = session
        self.restarts.rewind(target)
        strategy_journal.branch(self.path, gp, session, car["lap"], car["currentMs"], target)
        self._selection = None
        self.reviewed_lap = self.opening_cache = self.direction_offer = self.recovery_pending = self.assessment = None

    def _decision(self, gp, session, lap, clock):
        uid = session.split("/")[0]
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                """SELECT plan,label,lap,rowid FROM plan_decisions
                   WHERE gp=? AND uid=? AND superseded IS NULL AND (lap, clock)<=(?,?)
                   ORDER BY rowid DESC LIMIT 1""", (gp,uid,lap,clock)).fetchone()
            if row:
                data = json.loads(row[0])
                plan = Plan(data["start"],tuple((s["lap"],s["tyre"]) for s in data["stops"]),
                            data.get("strategyEvidence") or {"acceptedLap":row[2]})
                return (plan,row[1]),row[3]
            if db.execute("SELECT 1 FROM plan_decisions WHERE gp=? AND uid=? LIMIT 1",
                          (gp,uid)).fetchone():
                return (None,None),0
        return (self.saved_plan(gp, session), None),0

    def restore_decision(self, gp, session, lap, clock):
        return self._decision(gp, session, lap, clock)[0]

    def selection(self, gp, session, lap, clock):
        identity = (gp, session)
        stamp = (lap, clock)
        # Legacy callers do not have UDP ticks. A full lap rewind is an
        # explicit boundary for them. Never infer one from clock jitter.
        if (self.timeline.latest is None and self._selection and self._selection[0]==identity
                and lap < self._selected_at[0]):
            strategy_journal.branch(self.path, gp, session, lap, clock, None)
            self._selection=None
        if not self._selection or self._selection[0] != identity:
            selected,self.revision = self._decision(gp, session, lap, clock)
            self._selection = identity, selected
        self._selected_at = stamp
        return self._selection[1]

    def commit(self, gp, session, plan, *, decision=None):
        payload = json.dumps({**plan.wire(), **({"strategyEvidence":plan.evidence} if plan.evidence else {})})
        with closing(sqlite3.connect(self.path)) as db, db:
            if gp.startswith("live/"):
                if decision:
                    last=self.timeline.latest
                    tick=last[2] if last and session==f"{last[0]}/{last[1]}" else None
                    cursor=db.execute(
                        "INSERT INTO plan_decisions(gp,uid,lap,clock,label,plan,session,tick) VALUES(?,?,?,?,?,?,?,?)",
                        (gp, session.split("/")[0], *decision, payload,session,tick))
                    revision=cursor.lastrowid or 0
                else:
                    revision=0
                db.execute(
                    "INSERT OR REPLACE INTO live_plans VALUES(?,?,?)",
                    (gp, session, payload),
                )
        if gp.startswith("live/"):
            self.revision = revision
            self._selected_at = decision[:2] if decision else (0,0)
            self._selection = (gp, session), (plan, decision[2] if decision else None)


def settle_recovery(service, frame, clock):
    """Confirm a postponed SC service as the pack crosses the line.

    Only a new *delay* needs another observation. Never delay an actual
    opportunity, an emergency, a service or a change of flag. Use race
    time so polling the same snapshot twice cannot confirm a decision.
    """
    previous, service.recovery_pending = service.recovery_pending, None
    if (frame.get("updateReason") != "missed_stop" or frame.get("flag") not in ("SC", "VSC")
            or clock is None or frame.get("fittedLife", 0) in (None, 0)):
        return
    plan = next((r for r in frame["forecast"]["plans"] if r["id"]==frame.get("autoUpdate")), None)
    if not plan or (plan["stops"] and plan["stops"][0]["lap"]<=frame["lap"]):
        return
    key = (frame["session"], frame["lap"], frame.get("planRevision"), frame["flag"])
    path = tuple((s["lap"], s["tyre"]) for s in plan["stops"])
    first = since = clock
    if previous and previous[0] == key and clock >= previous[3]:
        first = previous[2]
        if previous[1] == path:
            since = previous[3]
    # Keep a confirmed value until commit. The monitor re-reads the same
    # instant once, immediately before writing the selected revision.
    service.recovery_pending = (key, path, first, since)
    if clock - since >= RADIO_DEBOUNCE_MS or clock - first >= NOTICE_MS:
        return
    for name in ("autoUpdate", "updateReason", "_reviewReady", "decisionMetrics"):
        frame.pop(name, None)
    frame.update(holdingPlan=True, pendingPitReview=True, holdReason="confirm_delay", strategyCall=None)


PUBLISHED_FIELDS = (
    "selectedPlan", "plan", "planRevision", "acceptedStops", "acceptedFinishPosition",
    "holdingPlan", "pendingPitReview", "awaitingStint", "pitLocked", "pitApproach",
    "planChangeReason", "strategyCall", "decisionRisk", "wearHold", "weatherReview",
    "decisionComparison", "decisionDisplay", "entryDeferred", "planUnavailable", "strategyError",
    "conditionalPit", "shadow", "holdReason", "pendingCrossover", "rainWatch",
    "forecast", "forecastWait", "previousDecisionReason", "decisionAction",
)


def decision_display(frame, basis, reviewed_rank):
    """Small read-only snapshot. Never publish a past offer as an open comparison."""
    lap = frame["lap"]
    stops = frame.get("acceptedStops")
    fc = frame.get("forecast") or {}
    car = frame["cars"][frame["player"]]
    if (stops is None or not fc or fc.get("acceptedAvailable") is False
            or frame.get("pendingPitReview") or frame.get("awaitingStint")
            or frame.get("planUnavailable") or frame.get("rainWatch")
            or car.get("pit") or car.get("retired") or frame.get("raceFinished")
            or frame.get("flag") == "RED" or any(s["lap"] < lap for s in stops)):
        return None
    display = {"lap": lap, "average": reviewed_rank}
    # A second review (e.g. SC or crossover) supersedes an earlier price
    # even within the same lap. The review cache is scoped to key + revision.
    if (basis.get("lap") != lap or basis.get("flag") != frame.get("flag")
            or basis.get("surface") != frame.get("weather", {}).get("surface")
            or basis.get("visits") != car.get("pitStops") or basis.get("tyre") != car.get("tyre")
            or frame.get("holdReason") or frame.get("decisionComparison")):
        return display
    metrics = basis.get("metrics") or {}
    display["average"] = reviewed_rank or (metrics.get("expectation") or {}).get("rank")
    if basis.get("action") not in ("revise", "renew"):
        return display
    previous = basis.get("priorStops")
    if previous is None or previous == stops:
        return display
    display.update(previous=previous, reason=basis.get("changeReason"))
    comparison = basis.get("comparison") or {}
    expected = comparison.get("expected")
    # Recovery may price two replacement schedules. Only label probabilities
    # as a switch from the old plan when both *complete* paths match.
    if (expected and comparison.get("change") and comparison.get("holdStops") == previous
            and comparison.get("attackStops") == stops and all(s["lap"] >= lap for s in previous)
            and expected.get("attackRank") == display["average"]):
        display["expected"] = {k: expected.get(k) for k in (
            "holdRank", "attackRank", "gain", "gainAfterError",
            "gainProbability", "sameProbability", "lossProbability",
        )}
    return display


class AdvisorView:
    def __init__(self, service, replay=False, *, directions=False):
        self.directions = directions and not replay
        self.service = service
        self.replay = replay
        self.version = 0
        self.profiles = {}
        self.legacy_basis = None
        self.weekend = None
        self.results = []
        self.career = None
        self.previous_reasons = []
        self.grid_kind = None
        self.rival_patterns = {}

    async def prepare(self, raw, root, cutoff):
        recording_start = str(raw.get("recordingId", "")).partition("-")[0]
        if not self.replay and recording_start.isdecimal():
            cutoff = min(cutoff, int(recording_start) // 1000)
        weekend = meeting(raw)
        live_fp = not self.replay and raw.get("sessionType") in (1, 2, 3, 4)
        revision = self.service.programmes.revision if live_fp else None
        context = (weekend, raw.get("uid"), cutoff if self.replay else revision)
        if self.weekend != context:
            self.weekend = context
            self.grid_kind = await asyncio.to_thread(self.service.preceding_grid_kind, raw, cutoff)
            self.rival_patterns = await asyncio.to_thread(rival_history.load,root,raw,cutoff)
            until = time_ns() // 1_000_000 if live_fp else cutoff
            self.results = await asyncio.to_thread(self.service.programmes.manual_results, weekend, until) if weekend else []
            season = season_key(raw)
            self.career = self.service.programmes.careers(season) if season else None
            self.previous_reasons = self.service.programmes.previous_reasons(raw) if season and "track" in raw and not self.replay else []
            self.profiles = strategy_profiles(self.results)

    def reset(self):
        self.legacy_basis = None
        self.version += 1

    def render(self, raw, *, pit_ms=20000, replay_plan=None, replay_label=None,
               viewer=False, published=None):
        # Each candidate prices its own remaining race from the observed car.
        if self.grid_kind and self.weekend and self.weekend[:2] == (meeting(raw), raw.get("uid")):
            raw = {**raw, "raceKind": self.grid_kind}
        car = None
        observed_raw = raw
        restart_services = []
        plan,label=replay_plan,replay_label
        if not self.replay and not raw.get("spectating"):
            car=next((c for c in raw.get("cars",()) if c["slot"]==raw.get("player")),None)
            if car and viewer:
                selected = self.service._selection
                if selected and selected[0] == (gp_key(raw, False), f'{raw["uid"]}/{raw["epoch"]}'):
                    plan,label = selected[1]
            elif car:
                if not self.service.timeline.accept(self.service,raw,car):
                    return None
                plan,label=self.service.selection(gp_key(raw,False),f'{raw["uid"]}/{raw["epoch"]}',car["lap"],car["currentMs"])
        if car and self.directions and raw.get("sessionType") in (15,16,17,19,20):
            if viewer:
                restart_services = (published or {}).get("restartServices", ())
            elif not raw.get("handoff"):
                restart_services = self.service.restarts.update(raw,car,plan)
            raw = strategy_restart.strategy_view(raw,restart_services)
            key=(meeting(raw),raw.get("uid"),raw.get("totalLaps"),self.service.chain.last,self.grid_kind)
            if not self.service.rules_cache or self.service.rules_cache[0]!=key:
                self.service.rules_cache=(key,self.service.chain.read(raw))
            previous=self.service.rules_cache[1]
            rules=self.service.chain.requirements(raw) or ((plan.evidence or {}).get("requiredTyres") if plan else None)
            if rules or previous:
                raw={**raw,"requiredTyres":rules or (previous or {}).get("required",())}
        matched = self.weekend and self.weekend[:2] == (meeting(raw), raw.get("uid"))
        if matched and self.rival_patterns:
            raw = {**raw, "rivalPatterns":self.rival_patterns}
        evidence = self.profiles.get(surface_for(raw["weather"])) if matched and raw.get("weather") in range(6) else None
        wing = tuple((raw.get("damagePercent") or {}).get(k,0) for k in ("frontLeft","frontRight"))
        restart = next((e[0] for e in raw.get("events",()) if e[1] in ("RDFL","LGOT")),None)
        def needs_review(current):
            current.update(wingDamage=wing, restartEvent=restart)
            return not viewer and lap_review_key(current)!=self.service.reviewed_lap

        frame = live_frame(raw, pit_ms=pit_ms, accepted_plan=plan, defer_policy=True, directions=self.directions,
                           review_needed=needs_review,
                           practice_rates=(evidence or {}).get("tyres"), practice_profiles=self.profiles if matched else None,
                           practice_fuel=(evidence or {}).get("kgPerLap"),practice_fuel_sd=(evidence or {}).get("fuelSd",0),
                           automatic=self.directions and not raw.get("handoff"), shared=published)
        if not frame or frame["player"] < 0:
            return frame
        if frame.get("isRace"):
            if restart_services:
                frame["restartServices"] = restart_services
            if not self.replay:
                frame["planRevision"] = self.service.revision
                frame["strategyClock"] = car.get("currentMs") if car else None
                frame["strategyTick"] = raw.get("timingFrame")
                if not viewer and frame.get("automaticStrategy"):
                    frame["pitApproach"] = self.service.approach.observe(raw, car)
            frame.update(wingDamage=wing,restartEvent=restart)
        if raw.get("requiredTyres"):
            frame["requiredTyres"]=raw["requiredTyres"]
        if matched and self.career and not self.replay:
            frame["careerSeason"] = self.career["season"]
        if evidence:
            frame["practiceEvidence"] = evidence
        if not self.replay or plan:
            frame["plan"] = plan.wire() if plan else {"start":frame["cars"][frame["player"]]["tyre"],"stops":[]}
            frame["selectedPlan"] = label
        if viewer and frame.get("automaticStrategy"):
            # WebSocket observers never advance the timeline, decide, or
            # overwrite the monitor's review cache. Timing stays at UI rate.
            if published and published.get("planRevision") == frame["planRevision"]:
                for field in PUBLISHED_FIELDS:
                    if field in published:
                        frame[field] = published[field]
            else:
                frame["pendingPitReview"] = True
                if plan:
                    frame["acceptedStops"] = remaining_stops(frame, plan)
                    frame["holdingPlan"] = True
            return frame
        if plan and "field" not in (plan.evidence or {}):
            key = (frame["session"], plan, (plan.evidence or {}).get("acceptedLap"))
            if not self.legacy_basis or self.legacy_basis[0] != key:
                self.legacy_basis = key, accepted(plan, frame)
            plan = self.legacy_basis[1]
        if frame.get("directionMode") and not frame.get("automaticStrategy") and not frame.get("activeDirection") and (forecast := frame.get("forecast")):
            offer = self.service.direction_offer
            if offer and offer[0] == raw["uid"] and any(p["id"] == offer[1] and usable_direction(p) for p in forecast["plans"]):
                forecast["recommended"] = offer[1]
            elif forecast.get("recommended") in ("A", "B"):
                self.service.direction_offer = (raw["uid"], forecast["recommended"])
        # Multiple dashboard and radio readers share one regular decision per lap.
        # A flag, weather crossover, serviced stop or exhausted wear reserve can
        # reopen it. A proposed decision stays available until the caller commits.
        review = None
        if frame.get("automaticStrategy"):
            review = lap_review_key(frame)
            frame["_lapReviewed"] = self.service.reviewed_lap == review
        if (car and frame.get("automaticStrategy") and not plan and frame.get("canPlan")
                and frame["lap"] == 1 and frame.get("stintHistoryReady") and not frame.get("paused")
                and not frame.get("observedStints") and not frame.get("raceAdvice",{}).get("serve_penalty")):
            entry = (frame["session"], raw.get("timingBranch"), raw.get("weather"), raw.get("safety"),
                     car.get("compound"), tuple(car.get("tyreSets", ())), self.service.chain.last,
                     raw.get("requiredTyres"),raw.get("weatherOutlook"),raw.get("totalLaps"),matched)
            cache = self.service.opening_cache
            if not cache or cache[0] != entry:
                prior = self.service.chain.read(raw)
                seed = opening(raw, self.profiles if matched else {}, raw.get("pitLossMs") or pit_ms, prior)
                cache = self.service.opening_cache = entry, seed
            if cache[1]:
                frame.update(openingPlan=cache[1], autoUpdate="A", updateReason="initial")
        if not frame.get("openingPlan"):
            apply_strategy(frame, plan)
            if restart_services and strategy_restart.completed_last_set(raw,frame,plan):
                frame["stintCheckpoint"] = True
            if frame.get("automaticStrategy") and car:
                settle_recovery(self.service,frame,car.get("currentMs"))
        reason = frame.get("updateReason")
        if matched and reason and reason in self.previous_reasons:
            frame["previousDecisionReason"] = reason
        if frame.pop("_reviewReady", False) and not (frame.get("autoUpdate") or frame.get("stintCheckpoint")):
            self.service.reviewed_lap = review
            frame["_reviewRank"] = ((frame.get("forecast") or {}).get("acceptedExpectation") or {}).get("rank")
            self.service.assessment = (review,self.service.revision,{
                k:frame[k] for k in ("holdReason","conditionalPit","shadow","decisionComparison","pendingCrossover","neutralDelayCheck","neutralResponseCheck","_reviewRank") if k in frame
            })
        elif frame.get("_lapReviewed") and not frame.get("autoUpdate"):
            saved = self.service.assessment
            if saved and saved[:2] == (review,self.service.revision):
                for field,value in saved[2].items():
                    frame.setdefault(field,value)
        frame.pop("_lapReviewed", None)
        reviewed_rank = frame.pop("_reviewRank", None)
        if plan:
            frame["acceptedStops"] = remaining_stops(frame, plan)
            basis = plan.evidence or {}
            if frame.get("automaticStrategy"):
                frame["decisionDisplay"] = decision_display(frame, basis, reviewed_rank)
            if frame.get("automaticStrategy") and basis.get("lap") == frame["lap"]:
                frame["decisionAction"] = basis.get("action")
                frame["decisionRisk"]=basis.get("metrics")
                frame["planChangeReason"] = basis.get("changeReason")
                if basis.get("condition") and basis["condition"].get("state")=="call":
                    frame["conditionalPit"]=basis["condition"]
                if matched and basis.get("changeReason") in self.previous_reasons:
                    frame["previousDecisionReason"] = basis["changeReason"]
        if current_forecast:=frame.get("forecast"):
            current_forecast.pop("_rankCases", None)
            current_forecast.pop("_holdTimes", None)
            current_forecast.pop("acceptedReactions",None)
            current_forecast.pop("reactionDrivers",None)
            current_forecast.pop("delayContext",None)
            current_forecast.pop("acceptedDelays",None)
            current_forecast.pop("neutralOptions", None)
            current_forecast.pop("weatherOptions", None)
            current_forecast.pop("searchOptions", None)
            current_forecast.pop("basePlan",None)
            current_forecast.pop("rankBoundaries",None)
            current_forecast.pop("attackOptions",None)
            for candidate in current_forecast["plans"]:
                candidate.pop("_finishTimes",None)
                candidate.pop("reactions",None)
                candidate.pop("serviceDelays",None)
                candidate.pop("responseRanksAtMs",None)
        if not self.replay and not raw.get("handoff"):
            self.service.observe(observed_raw if restart_services else raw, frame)
        if frame["isRace"] and frame.get("forecast"):
            car = next(c for c in raw["cars"] if c["slot"] == raw["player"])
            rates = (evidence or {}).get("tyres", {})
            for candidate in frame["forecast"]["plans"]:
                annotate_wear(candidate, car, rates)
        return frame
