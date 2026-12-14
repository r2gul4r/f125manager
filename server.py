"""Serve the accelerated Suzuka fixture and the built timing display on loopback."""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import lru_cache
from math import cos, floor, sin
from pathlib import Path
from threading import Event, Thread
from time import monotonic, time_ns
from typing import Annotated

from fastapi import (
    Body,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.staticfiles import StaticFiles

import f125_core
from demo_strategy import Plan, demo_conditions
from game_mfd import RacePitSync
from game_strategy_bridge import ACTIVE as ACTIVE_STRATEGY_STATES
from game_strategy_bridge import (
    NativeStrategyQueue,
    StrategyModes,
    current_sync,
    steam_race,
)
from game_strategy_bridge import router as strategy_bridge_router
from grid_menu import GridMenu
from live_timing import (
    COMPOUNDS,
    ExitTrends,
    PlanDisplay,
    connection_state,
    ddu_strategy_phase,
    recommend_plan,
    recommendation_reason,
)
from pit_approach import SAMPLE_MS, is_rollover
from pit_review import Sample, comparison, save_samples
from practice_programmes import PracticeMonitor, season_key, weekend_key
from practice_saves import PracticeSaves
from practice_sim import RaceSim, fp_input, strategy_profiles
from race import COLORS, DURATION, SCENES, TYRES, WEB_GRID, lap_time, snapshot
from race_life import planned_grid, race_context, restart_chart
from race_life import project as tyre_projection
from race_strategy import AdvisorView, RacePlanStore, gp_key, lap_review_key
from recordings import (
    analysis_view,
    catalog,
    catalog_stops,
    playback,
    recording_analysis,
)
from strategy_calls import accepted, usable_direction
from strategy_restart import strategy_view, with_history
from voice import volume
from voice.queries import (
    compared_plans,
    exit_ahead_call,
    pit_reading,
    plan_call,
    quick_topic,
    traffic_pace,
    tyre_condition,
    unavailable_plan,
    weather_call,
)
from voice.speech import english_line
from voice.strategy_radio import StrategyRadio
from weekend_plan import WeekendPlans
from wheel_input import WheelInput


def reconcile_next_tyre(sync, raw, frame):
    """Keep the next tyre aligned with the committed revision after service."""
    if not (isinstance(sync, RacePitSync) and frame and frame.get("automaticStrategy")
            and frame.get("acceptedStops") is not None and frame["mode"] == "race"
            and not frame.get("paused") and not frame.get("raceFinished")
            and not frame.get("pendingPitReview") and not frame.get("awaitingStint")
            and not frame.get("autoUpdate") and not frame.get("stintCheckpoint")
            and "serve_penalty" not in frame.get("raceAdvice", {})
            and frame.get("flag") != "RED"):
        return
    if frame.get("restartServices"):
        sync.observe(strategy_view(raw,frame["restartServices"]))
    if frame["acceptedStops"]:
        active = Plan(frame["cars"][frame["player"]]["tyre"],
                      tuple((s["lap"], s["tyre"]) for s in frame["acceptedStops"]))
        sync.ensure_next_tyre(raw, frame, active)
    if sync.session == (raw.get("uid"), raw.get("epoch")):
        sync.plan_revision = frame.get("planRevision", 0)


@asynccontextmanager
async def lifespan(app):
    host = os.getenv("F125_UDP_HOST", "127.0.0.1")
    port = int(os.getenv("F125_UDP_PORT", "20777"))
    app.state.pit_ms = int(os.getenv("F125_PIT_LOSS_MS", "20000"))
    if not 0 < app.state.pit_ms <= 120000:
        raise ValueError("F125_PIT_LOSS_MS must be in 1..120000")
    app.state.udp_address = f"{host}:{port}"
    app.state.udp_error = ""
    app.state.record_dir = Path(os.getenv("F125_RECORDING_DIR", Path(__file__).resolve().parent / "data" / "recordings"))
    app.state.advisor = RacePlanStore(app.state.record_dir)
    app.state.race_sim = RaceSim(app.state.advisor.programmes)
    app.state.grid_advisor = AdvisorView(app.state.advisor)
    app.state.grid_lock = asyncio.Lock()
    app.state.grid_menu = GridMenu()
    app.state.weekend_plans = WeekendPlans(app.state.advisor.programmes)
    app.state.ddu_last_schedule = None
    volume.initialize(app.state.record_dir)
    strategy_mode = os.getenv("F125_GAME_STRATEGY_MODE", "auto").strip().lower()
    app.state.strategy_modes = StrategyModes(strategy_mode, app.state.record_dir, native_snapshot)
    app.state.strategy_modes.refresh(app.state, force=True)
    try:
        app.state.udp = f125_core.UdpReceiver(host, port, app.state.record_dir, app.state.pit_ms)
        app.state.udp_address = f"{host}:{app.state.udp.port}"
    except OSError as exc:
        app.state.udp = None
        app.state.udp_error = str(exc)
    app.state.handoff = None
    app.state.handoff_analysis = None
    handoff = os.getenv("F125_HANDOFF_RECORDING")
    if handoff and app.state.udp is not None and Path(handoff).name == handoff:
        reader = f125_core.Replay.for_handoff(app.state.record_dir / handoff)
        app.state.handoff = {**reader.advance(reader.duration_ms), "recordingStartMs": int(handoff.split("-")[0])//1000}
        app.state.handoff_analysis = analysis_view(reader.analysis())
    radio = StrategyRadio(app.state.record_dir)
    app.state.strategy_radio = radio
    radio.trace = app.state.advisor.trace
    app.state.radio_snapshot = None
    wheel = WheelInput()
    subscribers: set[asyncio.Queue[str]] = set()
    app.state.wheel = wheel
    app.state.subscribers = subscribers
    live_subscribers: set[asyncio.Queue[str]] = set()
    app.state.live_subscribers = live_subscribers

    async def poll():
        while True:
            current_sync(app.state)
            for key in wheel.poll():
                for queue in subscribers | live_subscribers:
                    if not queue.full():
                        queue.put_nowait(key)
            if app.state.udp is not None:
                for number in app.state.udp.drain_udp_actions():
                    for queue in live_subscribers:
                        if not queue.full():
                            queue.put_nowait(f"udp/{number}")
            await asyncio.sleep(.016)

    task = asyncio.create_task(poll())
    # A single live view supplies audio even when the dashboard is closed.
    async def monitor_radio():
        view = AdvisorView(app.state.advisor, directions=True)
        try:
            while True:
                raw = native_snapshot()
                if connection_state(raw) != "Live" or raw.get("spectating") or raw.get("handoff"):
                    app.state.radio_snapshot = None
                    radio.update(None)
                elif raw.get("sessionType") in (15, 16, 17, 19, 20):
                    # One writer. Subscribers never move the evaluation clock.
                    identity = (raw.get("uid"), raw.get("epoch"))
                    await view.prepare(raw, app.state.record_dir, raw.get("recordingStartMs", time_ns() // 1_000_000))
                    raw = native_snapshot()
                    if (identity != (raw.get("uid"), raw.get("epoch")) or connection_state(raw) != "Live"
                            or raw.get("handoff") or raw.get("spectating")):
                        app.state.radio_snapshot = None
                        radio.update(None)
                        await asyncio.sleep(SAMPLE_MS / 1000)
                        continue
                    if isinstance(app.state.game_sync, RacePitSync):
                        app.state.game_sync.observe(raw)
                    frame = view.render(raw, pit_ms=app.state.pit_ms)
                    if frame and (frame.get("autoUpdate") or frame.get("stintCheckpoint")):
                        # Re-read the accepted direction and lap before a shared, headless commit.
                        raw = native_snapshot()
                        if (identity == (raw.get("uid"), raw.get("epoch")) and connection_state(raw) == "Live"
                                and not raw.get("handoff") and not raw.get("spectating")):
                            frame = view.render(raw, pit_ms=app.state.pit_ms)
                            if apply_direction_update(raw, frame):
                                frame = view.render(raw, pit_ms=app.state.pit_ms)
                        else:
                            frame = None
                    reconcile_next_tyre(app.state.game_sync, raw, frame)
                    app.state.radio_snapshot = (radio_context(raw), monotonic(), frame) if frame else None
                    radio.observe(frame)
                    if frame and frame.get("automaticStrategy"):
                        state = app.state.game_sync.status(raw) if isinstance(app.state.game_sync, RacePitSync) else None
                        await asyncio.to_thread(app.state.advisor.trace.observe,frame,state,raw=raw)
                else:
                    app.state.radio_snapshot = None
                    radio.update(None)
                await asyncio.sleep(SAMPLE_MS / 1000)
        finally:
            view.reset()

    async def monitor_practice():
        while True:
            sim = app.state.race_sim
            snapshot = native_snapshot()
            app.state.advisor.observe_finish(snapshot)
            raw = fp_input(snapshot)
            sim.observe(raw)
            if raw.get("sessionType") in range(1, 15) and not raw.get("handoff") and (raw.get("ageMs") or 0) < 2000:
                await asyncio.to_thread(app.state.weekend_plans.observe, raw, app.state.pit_ms)
            await asyncio.sleep(.1 if sim.active else .4)

    fp_task = asyncio.create_task(monitor_practice())
    monitor = asyncio.create_task(monitor_radio())
    practice_saves = PracticeSaves(app.state.record_dir, os.getenv("F125_PRACTICE_SAVE_DIR"))
    app.state.practice_saves = practice_saves
    stop_saves = Event()
    save_worker = Thread(target=practice_saves.run, args=(app.state.udp, stop_saves),
                         name="fp-save-recorder", daemon=True)
    save_worker.start()
    programme_monitor = PracticeMonitor(app.state.advisor.programmes)
    app.state.programme_monitor = programme_monitor
    try:
        yield
    finally:
        monitor.cancel()
        fp_task.cancel()
        await asyncio.gather(monitor, fp_task, return_exceptions=True)
        await asyncio.to_thread(radio.close)
        stop_saves.set()
        await asyncio.to_thread(save_worker.join)
        if isinstance(app.state.game_sync, RacePitSync) and app.state.game_sync.task:
            app.state.game_sync.task.cancel()
            await asyncio.gather(app.state.game_sync.task,return_exceptions=True)
        if app.state.udp is not None:
            app.state.udp.close()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        # Never let a stopped lifespan reclaim a subsequent session's MFD.
        app.state.strategy_modes = None
        app.state.steam_radio_frame = app.state.radio_snapshot = None


app = FastAPI(title="F1 25 Race Engineer", lifespan=lifespan)
app.include_router(strategy_bridge_router)
BUILD = Path(__file__).parent / "web" / "dist"
SESSION_START = monotonic()
PREVIEW_OFFSET = 44
GRID_SECONDS = 18
DNF_SECONDS = 10
LAPS = len(SCENES) - 1
# The sample retires ALO after his pit stop and subsequent return to racing.
DEMO_RETIREMENT_AT = (LAPS - 1) * DURATION + 13


def demo_elapsed():
    return monotonic() - SESSION_START + GRID_SECONDS + PREVIEW_OFFSET


def demo_phase(elapsed):
    race_seconds = LAPS * DURATION
    session, offset = divmod(elapsed, GRID_SECONDS + race_seconds + DNF_SECONDS)
    if offset < GRID_SECONDS:
        return int(session), "grid", 0
    if offset < GRID_SECONDS + race_seconds:
        return int(session), "race", offset - GRID_SECONDS
    return int(session), "dnf", race_seconds - .001


@dataclass(frozen=True)
class DriverRuling:
    driver: str
    kind: str
    reason: str
    seconds: int = 0


@dataclass(frozen=True)
class PenaltyServed:
    driver: str
    kind: str
    seconds: int = 0


RULING_LABELS = {
    "black_white": "흑백기 경고", "time": "시간 페널티",
    "drive_through": "드라이브스루", "stop_go": "스톱 앤 고",
}

# One group per simulated lap, starting with the demo history on L10.
CUES = (
    (("NOR", "선두 진입", "P2 → P1 · 첫 선두 교체"), ("SAI", "피트 진입", "미디엄 사용 9랩 · 피트인"), ("SAI", "트랙 복귀", "하드로 교체 · P16 복귀")),
    (("", "옐로 플래그", "S2 황색기 · 추월 제한"), ("ALB", "피트 진입", "소프트 사용 10랩 · 피트인"), ("", "그린 플래그", "S2 황색기 해제")),
    (("VER", "선두 진입", "NOR 추월 · P2 → P1"), ("ALB", "트랙 복귀", "미디엄으로 교체 · P18 복귀"), ("HAM", "개인 최고 랩", "1:34.108 · 0.216초 단축")),
    (("VER", "선두 유지", ""), ("OCO", "추월 성공", "BEA 추월 · P15 → P14"), ("RUS", "개인 최고 랩", "1:33.714 · 0.108초 단축")),
    (("VER", "선두 유지", ""), ("GAS", "9위 진입", "SAI 추월 · P10 → P9"), ("PIA", "개인 최고 랩", "1:33.422 · 0.153초 단축")),
    (("LEC", "5위 진입", "HAM 추월 · P6 → P5"), DriverRuling("HUL", "drive_through", "피트 출구 적색등 위반"), ("ANT", "개인 최고 랩", "1:34.284 · 0.192초 단축")),
    (("HAM", "6위 진입", "ALO 추월 · P7 → P6"), ("ALO", "7위 진입", "GAS 추월 · P8 → P7"), ("GAS", "개인 최고 랩", "1:33.986 · 0.087초 단축")),
    (PenaltyServed("HUL", "drive_through"), ("YOU", "8위 진입", "GAS 추월 · P9 → P8"), DriverRuling("YOU", "time", "충돌 유발", seconds=5)),
    (("YOU", "개인 최고 랩"), ("GAS", "추격 시작"), DriverRuling("YOU", "black_white", "트랙 리밋 반복 위반")),
    (DriverRuling("GAS", "black_white", "트랙 리밋 반복 위반"), ("YOU", "앞차 추격"), ("VER", "선두 유지")),
    (("ALO", "피트 진입"), ("YOU", "7위 진입"), ("ALO", "타이어 교체")),
    (("", "세이프티카"), ("ALO", "하드 장착"), DriverRuling("GAS", "time", "충돌 유발", seconds=5)),
    (("", "VSC 발령"), DriverRuling("YOU", "time", "트랙 리밋 추가 위반", seconds=3), DriverRuling("KIM", "stop_go", "세이프티카 규정 위반", seconds=10)),
    (("", "그린 플래그"), PenaltyServed("YOU", "time", 5), PenaltyServed("GAS", "time", 5),
     ("ALO", "주행 재개"), PenaltyServed("YOU", "time", 3), PenaltyServed("KIM", "stop_go", 10)),
)


@lru_cache(maxsize=32)
def event_detail(lap, seconds, driver, label):
    if not driver:
        return {"세이프티카": "SC 투입 · 대열 주행", "VSC 발령": "VSC 시작 · 감속 주행",
                "그린 플래그": "VSC 종료 · 정상 주행 재개"}[label]
    cars = snapshot(lap - 17, seconds, drivers=WEB_GRID).cars
    index = next(i for i, car in enumerate(cars) if car.code == driver)
    car = cars[index]
    if label == "피트 진입":
        return f"P{index + 1} · {TYRES[car.tyre]} {car.age}랩 사용"
    if label == "하드 장착":
        return f"{TYRES[car.tyre]} · 새 스틴트 {car.age}랩"
    if label == "타이어 교체":
        return "소프트 탈거 · 하드로 교체"
    if label == "개인 최고 랩":
        return f"{lap_time(car.last)} · P{index + 1}"
    if index:
        ahead = cars[index - 1]
        return f"P{index + 1} · 앞차 {ahead.code}까지 {car.gap - ahead.gap:.3f}초"
    return f"P1 · 2위와 {cars[1].gap - car.gap:.3f}초"


# Seconds within the repeating presentation fixture. Empty sectors mean the whole track.
FLAG_CHANGES = (
    (6, "YELLOW", (2,), "옐로 플래그", "S2 황색기 · 추월 제한"),
    (14, "TRACK CLEAR", (), "그린 플래그", "S2 황색기 해제"),
    (32, "YELLOW", (), "옐로 플래그", "전 구간 황색기"),
    (38, "RED", (), "레드 플래그", "전 구간 적색기"),
    (46, "TRACK CLEAR", (), "그린 플래그", "적색기 해제 · 주행 재개"),
)


def track_flags(offset, scene):
    if scene in (4, 5):
        return ("SC" if scene == 4 else "VSC"), ()
    for at, flag, sectors, _, _ in reversed(FLAG_CHANGES):
        if offset >= at:
            return flag, sectors
    return "TRACK CLEAR", ()


def race_control_snapshot(elapsed):
    cycle, offset = divmod(int(elapsed), LAPS * DURATION)
    events = []
    pending: dict[str, list[DriverRuling]] = {}
    leader = None
    for lap, cues in enumerate(CUES, start=10):
        for cue, entry in enumerate(cues):
            timestamp = (lap - 18) * DURATION + cue * DURATION // len(cues)
            if timestamp > offset:
                return events[::-1], pending
            identity = {"id": f"{cycle}:{timestamp}", "lap": lap}
            if isinstance(entry, PenaltyServed):
                # Identical rulings are served oldest first, one at a time.
                penalties = pending[entry.driver]
                served = next(p for p in penalties if (p.kind, p.seconds) == (entry.kind, entry.seconds))
                penalties.remove(served)
                detail = RULING_LABELS[entry.kind]
                if entry.seconds:
                    detail += f" {entry.seconds}초"
                events.append({**identity, "driver": entry.driver, "label": "페널티 이행", "detail": detail})
                continue
            if isinstance(entry, DriverRuling):
                if entry.kind != "black_white":
                    pending.setdefault(entry.driver, []).append(entry)
                events.append({**identity, "driver": entry.driver, "label": RULING_LABELS[entry.kind],
                               "detail": entry.reason, "ruling": entry.kind, "seconds": entry.seconds})
                continue
            driver, label, *history_detail = entry
            if label in ("랩 완료", "속도 유지", "대열 유지"):
                continue
            if label in ("선두 진입", "선두 유지"):
                if driver == leader:
                    continue
                leader = driver
            events.append({**identity, "driver": driver, "label": label,
                           "detail": history_detail[0] if history_detail else
                           event_detail(lap, timestamp % DURATION, driver, label)})
    return events[::-1], pending


@lru_cache(maxsize=7)
def lap_records(scene):
    """Build consistent lap, sector and personal-best values for the sample once per lap."""
    records = {}
    for lap_index in range(scene + 1):
        frame = snapshot(lap_index, 0, drivers=WEB_GRID)
        for car in frame.cars:
            slot = WEB_GRID.index(car.code)
            last = round(car.last * 1000)
            s1 = round(last * .335 + 480 * sin(slot + lap_index))
            s2 = round(last * .423 + 630 * cos(slot * .8 + lap_index))
            sectors = [s1, s2, last - s1 - s2]
            prior = records.get(car.code)
            best = min(last, prior["bestMs"]) if prior else last
            personal = [min(a, b) for a, b in zip(sectors, prior["personal"])] if prior else sectors
            records[car.code] = {"lastMs": last, "bestMs": best, "sectors": sectors, "personal": personal}
    return records


MINIS_PER_SECTOR = 8
MINIS_PER_LAP = 3 * MINIS_PER_SECTOR


@lru_cache(maxsize=12)
def mini_samples(lap):
    """Split each mock sector into eight timed segments, preserving its exact total."""
    records = lap_records(min(LAPS, max(0, lap - 16)))
    field = []
    for slot, code in enumerate(WEB_GRID):
        splits = []
        for sector, total in enumerate(records[code]["sectors"]):
            weights = [1 + .20 * sin(i + sector) + .035 * cos(lap + i * .7 + slot)
                       for i in range(MINIS_PER_SECTOR)]
            scale = total / sum(weights)
            values = [round(weight * scale) for weight in weights]
            values[-1] += total - sum(values)
            splits.extend(values)
        field.append(splits)
    return field


@lru_cache(maxsize=12)
def mini_colours(lap):
    # Seed the demo with three preceding laps. Compare only to completed laps.
    history = [mini_samples(previous) for previous in range(14, lap)]
    personal = [[min(times) for times in zip(*(field[slot] for field in history))]
                for slot in range(len(WEB_GRID))]
    best = [min(times) for times in zip(*personal)]
    return [[("fastest" if ms < best[i] else "personal" if ms < personal[slot][i] else "normal")
             for i, ms in enumerate(samples)] for slot, samples in enumerate(mini_samples(lap))]


def live_splits(slot, elapsed, car, grid):
    if grid:
        return [], [None]*3
    # Use the same unwrapped distance as the map. Each car clears its own strip at the line.
    distance = .48 + elapsed / DURATION - car.gap / 94
    lap = 18 + floor(distance)
    count = int(car.phase * MINIS_PER_LAP)
    if count == 0:
        # Keep the finished lap visible until the first new split arrives.
        lap -= 1
        count = MINIS_PER_LAP
    samples = mini_samples(lap)[slot]
    sector_times = [sum(samples[i:i+MINIS_PER_SECTOR]) if count >= i+MINIS_PER_SECTOR else None
                    for i in range(0, MINIS_PER_LAP, MINIS_PER_SECTOR)]
    return mini_colours(lap)[slot][:count], sector_times


@lru_cache(maxsize=8)
def completed_laps(scene):
    """Only laps that have crossed the line. The opening frame includes L17."""
    history = []
    if scene:
        # Two historical racing laps seeded before the first frame of this replay.
        # These are part of its initial history, available from the first racing frame.
        for n in (15, 16):
            records = {code: {"lastMs": round((92.9 + slot * .12) * 1000
                                               + 160 * sin(n + slot) + 60 * (n - 15))}
                       for slot, code in enumerate(WEB_GRID)}
            history.append((n, "Clean", records))
    for index in range(1, scene + 1):
        lap = 16 + index
        start = (index - 2) * DURATION
        flags = {track_flags(t, index - 1)[0] for t in range(start, start + DURATION)}
        dry = all(demo_conditions(t)["surface"] == "Dry" for t in range(start, start + DURATION))
        state = next((f for f in ("RED", "SC", "VSC", "YELLOW") if f in flags), "Clean" if dry else "Wet")
        history.append((lap, state, lap_records(index)))
    return history


def build_forecast(entries, history, lap, weather, flag, scheduled, pit_loss_ms=12100):
    active = [c for c in entries.values() if not c["retired"]]
    if entries["YOU"]["retired"] or lap >= 27:
        return None
    field = []
    for c in active:
        code = c["code"]
        mounted = max(1, lap) - c["age"]
        samples = [(n-mounted, record[code]["lastMs"]) for n, state, record in history
                   if n >= mounted and state == "Clean" and not (code == "ALO" and n == 20)]
        field.append((code, c["gapMs"], c["tyre"], c["age"], lap_records(0)[code]["lastMs"], samples))
    player = next(i for i, c in enumerate(active) if c["code"] == "YOU")
    surface = {"Dry": 0, "Damp": 1, "Standing water": 2}[weather["surface"]]
    # Demo uses a five-second nose change. The live feed uses calibrated service losses.
    current_loss = round(pit_loss_ms * .6) if flag in ("SC","VSC") else pit_loss_ms
    result = f125_core.race_forecast(field, player, (max(1, lap), 27),
                                     (surface, not surface and weather["rain"] == "Light rain", flag in ("SC", "VSC")),
                                     pit_loss_ms, scheduled if lap else [],
                                     quick_losses=[[(ms,0),(ms+5000,0)] for ms in (current_loss,pit_loss_ms)],
                                     lap_fraction=1-entries["YOU"]["phase"] if lap else 1.)
    for plan in result["plans"]:
        at, tyre = plan["stop"]
        plan["stop"] = {"lap": at, "tyre": tyre}
    result["recommended"] = recommend_plan(result["plans"], entries["YOU"]["position"])
    result["cleanSamples"] = len(field[player][-1])
    return result


def timing_snapshot(elapsed, mode="race", start_tyre="M", scheduled=()):
    scene = 0 if mode == "grid" else 1 + int(elapsed / DURATION) % LAPS
    frame = snapshot(scene, 0 if not scene else elapsed % DURATION, start_tyre, drivers=WEB_GRID)
    by_code = {car.code: car for car in frame.cars}
    grid = [by_code[code] for code in WEB_GRID]
    ranking = f125_core.timing_order([round(car.gap * 1000) for car in grid])
    entries = {}
    events, pending = race_control_snapshot(elapsed)
    cycle, offset = divmod(int(elapsed), LAPS * DURATION)
    alo_retired = offset >= DEMO_RETIREMENT_AT
    if alo_retired:
        events.append({"id": f"{cycle}:{DEMO_RETIREMENT_AT}:retired", "lap": frame.lap,
                       "driver": "ALO", "label": "리타이어", "detail": "모의 레이스 · 주행 종료"})
    flag, yellow_sectors = track_flags(offset, scene)
    for at, _, _, label, detail in FLAG_CHANGES:
        if offset >= at:
            events.append({"id": f"{cycle}:{at}:flag", "lap": 18 + at // DURATION,
                           "driver": "", "label": label, "detail": detail})
    events.sort(key=lambda event: int(event["id"].split(":")[1]), reverse=True)
    if not scene:
        events, pending, flag, yellow_sectors = [], {}, "GRID", ()
    records = lap_records(scene)
    for position, (slot, interval_ms) in enumerate(ranking, 1):
        car = grid[slot]
        retired = (scene > 0 and alo_retired and car.code == "ALO") or (mode == "dnf" and car.code == "YOU")
        if retired and car.code == "ALO":
            stopped = snapshot(scene, DEMO_RETIREMENT_AT % DURATION, drivers=WEB_GRID)
            car = next(c for c in stopped.cars if c.code == car.code)
        speed = 218 + 60 * cos(car.phase * 12.57) + 37 * sin(car.phase * 31.42)
        if frame.caution:
            speed *= .53 if scene == 4 else .68
        pit = car.code == "ALO" and scene == 3 and elapsed % DURATION < 13
        minis, live_sectors = live_splits(slot, DEMO_RETIREMENT_AT if retired and car.code == "ALO"
                                          else elapsed % (LAPS * DURATION), car, scene == 0)
        entries[car.code] = {
            "code": car.code, "color": COLORS[car.code], "position": position,
            "change": slot + 1 - position, "gapMs": round(car.gap * 1000),
            "intervalMs": interval_ms, "tyre": car.tyre, "age": car.age,
            "stints": [{"tyre": tyre, "laps": laps} for tyre, laps in car.stints],
            "minis": minis, "liveSectors": live_sectors,
            "phase": car.phase, "speed": 0 if retired or not scene else 80 if pit else round(speed), "pit": pit, "retired": retired,
            "pendingPenalties": [{"kind": p.kind, "seconds": p.seconds} for p in pending.get(car.code, [])],
            **(records[car.code] if scene else {"lastMs": 0, "bestMs": 0, "personal": [0]*3, "sectors": [0]*3}),
        }
    history = completed_laps(scene)
    weather = demo_conditions(offset if scene else 0)
    forecast = build_forecast(entries, history, frame.lap, weather, flag, scheduled)
    return {
        "forecast": forecast, "paceHistory": [(n, r["YOU"]["lastMs"], state) for n, state, r in history[-5:]],
        "serviceTimes": [[(3000, 0), (8000, 0)]] * 2,
        "session": cycle, "mode": mode, "weather": weather,
        "analysis": demo_analysis(scene, flag, ranking, entries),
        "lap": frame.lap, "scene": SCENES[scene], "flag": flag, "yellowSectors": list(yellow_sectors),
        # Illustrative marshal posts for the demo. The live feed supplies the game's posts.
        "marshalZones": [(start, 3 if flag == "YELLOW" and (not yellow_sectors or start == .44) else 0)
                         for start in (0, .12, .25, .37, .44, .49, .62, .78, .91)],
        "events": events, "player": WEB_GRID.index("YOU"),
        "cars": [entries[name] for name in WEB_GRID],
    }


def demo_analysis(scene, flag, ranking, entries):
    """Use the latest completed fixture lap. Only the opening pair of scenes has
    a clean sample since the last pit, neutralisation or opponent change."""
    waiting = {"chase": None, "defend": None}
    if scene not in (1, 2) or flag != "TRACK CLEAR" or entries["YOU"]["retired"]:
        return waiting
    ordered = [entries[WEB_GRID[slot]] for slot, _ in ranking]
    me = entries["YOU"]
    index = me["position"] - 1

    def pace(leader, follower):
        if any(c["pit"] or c["retired"] for c in (leader, follower)):
            return None
        result = f125_core.closing_pace(follower["intervalMs"], leader["lastMs"], follower["lastMs"])
        if result is None:
            return None
        return {"deltaMs": result[0], "laps": result[1], "lap": 16 + scene,
                "leader": leader["code"], "follower": follower["code"]}

    active = [c for c in ordered if not c["retired"]]
    if any(c["lastMs"] <= 0 or c["pit"] for c in active):
        return waiting
    return {"chase": pace(ordered[index-1], me) if index else None,
            "defend": pace(me, ordered[index+1]) if index+1 < len(ordered) else None}


@app.get("/api/settings/radio-volume")
def radio_volume():
    return volume.levels(app.state.record_dir)


@app.get("/api/settings/radio-preview/{channel}")
def radio_preview(channel: str):
    if channel not in ("voice", "cue"):
        raise HTTPException(404, "Unknown radio channel")
    try:
        if channel == "voice":
            clip = app.state.strategy_radio.preview()
        else:
            from voice.radio_cue import load_radio_cue

            clip = load_radio_cue()
    except (FileNotFoundError, ValueError, OSError, ImportError) as exc:
        raise HTTPException(503, "Radio preview audio unavailable") from exc
    return Response(clip, media_type="audio/wav", headers={"Cache-Control": "no-cache"})


@app.put("/api/settings/radio-volume/{channel}")
def change_radio_volume(channel: str, percent: Annotated[int, Body(embed=True, strict=True, ge=0, le=100)]):
    try:
        volume.set_level(app.state.record_dir, channel, percent)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"percent":percent}


@app.get("/api/ddu/tyre-life")
async def ddu_tyre_life(laps: Annotated[int | None, Query(ge=2, le=100)] = None,
                        soft_wear: Annotated[int, Query(ge=0, le=100)] = 0):
    async with app.state.grid_lock:
        raw = race_context(native_snapshot())
        session = [str(raw.get("uid") or 0), raw.get("epoch")]
        status = connection_state(raw)
        phase = ddu_strategy_phase(raw)
        frame = published_frame(raw)
        if status == "Live" and phase is None and frame and frame.get("isRace") and not frame.get("raceFinished"):
            phase = "race" if frame["mode"] == "race" else None
        chart = None
        settings = None
        weekend = None
        source = "telemetry"
        if phase and status not in ("Last recording", "UDP disconnected", "Stale data"):
            advisor = app.state.grid_advisor
            await advisor.prepare(raw, app.state.record_dir, time_ns() // 1_000_000)
            if advisor.grid_kind:
                raw = {**raw, "raceKind": advisor.grid_kind}
            if phase == "grid":
                settings = await asyncio.to_thread(app.state.grid_menu.read, (*session, raw.get("timingBranch")))
                latest = race_context(native_snapshot())
                if (radio_context(latest) != radio_context(raw) or ddu_strategy_phase(latest) != "grid"
                        or connection_state(latest) != status):
                    return {"session": session, "onGrid": False, "phase": None, "source": source, "chart": None}
                context={**latest, "raceKind": raw.get("raceKind")}
                chain=getattr(app.state.advisor,"chain",None)
                prior=chain.read(context) if chain else None
                if chain:
                    chain.observe_menu(session[0],settings)
                    context["requiredTyres"]=chain.requirements(context) or (prior or {}).get("required",())
                chart = planned_grid(context, advisor.profiles,
                                        latest.get("pitLossMs") or app.state.pit_ms, settings, prior=prior)
                if chain and chart and chart.get("segments"):
                    from live_timing import race_kind, surface_for
                    from practice_sim import meeting
                    chain.remember(meeting(context),race_kind(context) or (settings.kind if settings else None),
                                   chart,uid=context["uid"],required=chart.get("required",()),
                                   surface=surface_for(context["weather"]))
            elif frame:
                chart = await asyncio.to_thread(restart_chart if phase=="red" else tyre_projection, raw, frame, advisor.profiles,
                                                raw.get("pitLossMs") or app.state.pit_ms)
            if chart and phase=="race" and frame:
                chart.update(revision=frame.get("planRevision"), target=frame.get("acceptedFinishPosition"),change=frame.get("planChangeReason"),
                             locked=frame.get("pitLocked"),risk=frame.get("decisionRisk"),
                             condition=frame.get("conditionalPit"), holdReason=frame.get("holdReason"),
                             comparison=frame.get("decisionComparison"), decisionDisplay=frame.get("decisionDisplay"),
                             lap=frame.get("lap"), fittedLife=frame.get("fittedLife"))
            car: dict = next((c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), {})
            service = (car.get("pitStops", 0), tuple(end for end, _ in car.get("stints", ()) if end < 255))
            key = (tuple(session), raw.get("timingBranch"), raw.get("player"), service,
                   (frame or {}).get("planRevision"))
            prior = getattr(app.state, "ddu_last_schedule", None)
            if chart and chart["segments"] and phase!="red":
                stints = chart["segments"]
                stops = [{"lap": s["start"], "tyre": s["tyre"]} for s in stints[1:]]
                app.state.ddu_last_schedule = (key, car.get("lap", 0), stints[0]["tyre"], stops)
            elif phase in ("grid","red"):
                app.state.ddu_last_schedule = None
            elif phase in ("race", "red") and frame and prior and prior[0] == key:
                _, last_lap, fitted, stops = prior
                lap = car.get("lap", 0)
                if (last_lap <= lap and COMPOUNDS.get(car.get("compound", -1)) == fitted
                        and (not stops or stops[0]["lap"] >= lap) and not frame.get("pendingPitReview")
                        and not frame.get("awaitingStint") and frame.get("acceptedStops") is None):
                    chart = await asyncio.to_thread(tyre_projection, raw, {**frame, "acceptedStops": stops},
                                                    advisor.profiles, raw.get("pitLossMs") or app.state.pit_ms)
                    if chart:
                        # The cached path already passed the session, service
                        # and revision checks above. Keep the same display key.
                        chart.update(carried=True, revision=frame.get("planRevision"))
        if chart is None and (not raw.get("cars") or status in ("Paused", "Stale data", "UDP disconnected", "Last recording")):
            phase = None
            settings = await asyncio.to_thread(app.state.grid_menu.read, (*session, raw.get("timingBranch")))
            if settings:
                latest = race_context(native_snapshot())
                if radio_context(latest) != radio_context(raw) or connection_state(latest) != status:
                    return {"session": session, "onGrid": False, "phase": None, "source": source, "chart": None}
                race_laps, weather, kind = settings.laps, settings.weather, settings.kind
                profiles = {}
                if not raw.get("cars") and not raw.get("handoff") and session[0] != "0":
                    store = app.state.advisor.programmes
                    weekend = await asyncio.to_thread(store.indexed_race_weekend, session[0], race_laps)
                    if weekend:
                        runs = await asyncio.to_thread(store.manual_results, weekend, time_ns() // 1_000_000)
                        profiles = strategy_profiles(runs)
                latest = race_context(native_snapshot())
                if radio_context(latest) != radio_context(raw) or connection_state(latest) != status:
                    return {"session": session, "onGrid": False, "phase": None, "source": source, "chart": None}
                # A previous session or a held recording cannot supply today's allocation.
                inventory = latest.get("gridTyreSets") if (not latest.get("cars") and
                    not latest.get("handoff") and status == "Waiting for timing" and
                    latest.get("sessionType") in (None, 0, 15, 16, 17, 19, 20) and
                    latest.get("gridRaceDistance", race_laps) == race_laps) else None
                chart = planned_grid({"sessionType":15, "raceKind":kind, "totalLaps":race_laps,
                                         "weather":weather, "gridTyreSets":inventory},
                                        profiles, app.state.pit_ms, settings)
                chain=getattr(app.state.advisor,"chain",None)
                if chain and not latest.get("handoff") and status == "Waiting for timing":
                    chain.observe_menu(session[0],settings)
                    if weekend and inventory and chart and chart.get("segments"):
                        chain.remember(weekend,kind,chart,uid=session[0],required=settings.required,
                                       surface=0 if weather<3 else 1 if weather==3 else 2)
                source, phase = "menu", "grid"
        identity = raw.get("sessionIdentity")
        context = {**raw, "seasonLink":identity[1], "weekendLink":identity[2], "track":identity[3],
                   "sessionType":identity[4]} if identity else raw
        stage = context.get("sessionType")
        between = not stage and not raw.get("cars")
        planning = stage in range(1,15) or between or phase == "grid"
        pending = not chart or (not chart["segments"] and (not settings or
                                chart.get("gridMessage") == "Waiting for tyre set inventory from the game"))
        planner = getattr(app.state, "weekend_plans", None)
        if planning and pending and planner and not raw.get("spectating"):
            detached = (between and not weekend) or bool(raw.get("handoff"))
            verified_menu = settings if not detached else None
            distance = (verified_menu.laps if verified_menu else context.get("totalLaps")) if phase == "grid" and not detached else laps
            preview = await asyncio.to_thread(planner.preview, context, app.state.pit_ms, distance,
                                              key=weekend, detached=detached,
                                              soft_wear=0 if verified_menu else soft_wear, menu=verified_menu)
            latest = race_context(native_snapshot())
            if preview and radio_context(latest) == radio_context(raw) and ddu_strategy_phase(latest) == ddu_strategy_phase(raw):
                chart, phase, source = preview, "weekend", "weekend"
        return {"session": session, "onGrid": phase == "grid", "phase": phase, "source": source, "chart": chart}


@app.get("/api/health")
def health():
    return {"source": "live", "native_core": f125_core.__name__, "version": f125_core.__version__, "udp": udp_info(native_snapshot())}


def native_snapshot():
    if app.state.udp is None:
        return {"error":app.state.udp_error, "accepted":0, "rejected":0, "ageMs":None, "format":0}
    raw = app.state.udp.snapshot()
    held = app.state.handoff
    if held is not None:
        if raw.get("cars") or (raw.get("uid") and raw["uid"] != "0" and raw["uid"] != held["uid"]):
            app.state.handoff = None
            app.state.handoff_analysis = None
        else:
            return {**held, **{k: raw.get(k) for k in ("accepted", "rejected", "ageMs", "recordDropped", "recordError")}, "handoff": True}
    return raw


def udp_info(raw):
    return {"address":app.state.udp_address, "status":connection_state(raw),
            **{k:raw.get(k) for k in ("ageMs","format","accepted","rejected","error","recordDropped","recordError")}}


def radio_context(raw):
    player = raw.get("player")
    car = next((c for c in raw.get("cars", ()) if c["slot"] == player), {})
    return (raw.get("uid"), raw.get("epoch"), raw.get("timingBranch"), player,
            car.get("lap"), car.get("pit"), car.get("result"), car.get("flag"), car.get("compound"),
            car.get("pitStops"), tuple(car.get("stints", ())), raw.get("weather"),
            raw.get("safety"), raw.get("paused"), raw.get("totalLaps"), raw.get("spectating"))


def published_frame(raw):
    cached = getattr(app.state, "radio_snapshot", None)
    if not cached or not cached[2] or cached[0] != radio_context(raw) or raw.get("handoff"):
        return None
    frame = cached[2]
    if ("planRevision" in frame and
            (frame["planRevision"] != app.state.advisor.revision or monotonic() - cached[1] > 1.2)):
        return None
    return frame


@app.get("/api/recordings")
def recordings():
    return catalog(app.state.record_dir, app.state.advisor.programmes.save_names())


def review_directory(recording: str):
    if not re.fullmatch(r"\d+-[0-9a-f]{16}", recording):
        raise HTTPException(404, "Unknown recording")
    path = app.state.record_dir / recording
    if not path.is_dir():
        raise HTTPException(404, "Unknown recording")
    return path


@app.post("/api/recordings/{recording}/displayed-exits", status_code=204)
def capture_displayed_exits(recording: str, samples: Annotated[list[Sample], Body(max_length=128)]):
    save_samples(review_directory(recording), samples)


@app.get("/api/recordings/{recording}/strategy-review")
def recorded_strategy(recording: str):
    from strategy_review import recording_review
    try:
        return recording_review(review_directory(recording))
    except (FileNotFoundError, ValueError, OSError) as exc:
        raise HTTPException(503,"Recording unavailable") from exc


@app.get("/api/recordings/{recording}/pit-review")
def pit_review(recording: str):
    directory = review_directory(recording)
    try:
        data = json.loads((directory / "manifest.json").read_bytes())
        return comparison(directory, catalog_stops(directory, data), data["durationMs"])
    except (FileNotFoundError, ValueError, OSError) as exc:
        raise HTTPException(503, "Recording unavailable") from exc


@app.get("/api/practice-saves")
def practice_save_report():
    raw = native_snapshot()
    report = app.state.practice_saves.report()
    runs = app.state.advisor.programmes.results(weekend_key(raw), time_ns() // 1_000_000)
    for session in report["sessions"]:
        observed = [r for r in runs if r["session"] == session["uid"]]
        if observed:
            counts = {}
            for run in observed:
                counts[run["programme"]] = counts.get(run["programme"], 0) + 1
            session.update(classification="programme-screen", programmeCounts=counts,
                           unclassifiedLaps=sum(not any(r["firstLap"] <= int(lap) <= r["lastLap"]
                                                        for r in observed) for lap in session["laps"]))
    return {**report, "screen": app.state.programme_monitor.status, "programmes": runs}


@app.get("/api/career")
def current_career():
    season = season_key(native_snapshot())
    store = app.state.advisor.programmes
    return {**store.careers(season), "sessions": store.archive(season) if season else []}


@app.post("/api/career")
def name_career(body: Annotated[dict, Body()]):
    season = season_key(native_snapshot())
    if not season or season != body.get("season"):
        raise HTTPException(409, "활성 마이팀 시즌이 바뀜")
    save = body.get("save")
    if not isinstance(save, str) or not 1 <= len(save.strip()) <= 80:
        raise HTTPException(422, "세이브 이름은 1~80자")
    app.state.advisor.programmes.bind(season, save.strip())
    return current_career()


@app.get("/api/analysis/{recording}")
def analysis(recording: str):
    if recording == "live":
        if app.state.udp is None:
            raise HTTPException(503, "UDP unavailable")
        if app.state.handoff_analysis is not None and native_snapshot().get("handoff"):
            return {**app.state.handoff_analysis, "held":True}
        return analysis_view(app.state.udp.analysis())
    if not any(r["id"] == recording for r in catalog(app.state.record_dir)):
        raise HTTPException(404, "Recording unavailable")
    directory = app.state.record_dir / recording
    return recording_analysis(directory,(directory/"manifest.json").stat().st_mtime_ns)


@app.websocket("/ws/replay/{recording}")
async def replay(socket: WebSocket, recording: str):
    await playback(socket, app.state.record_dir, recording, app.state.subscribers, app.state.wheel,app.state.advisor)


def timing_radio(question, raw, frame):
    topic = quick_topic(question)
    if topic is None:
        return None
    late = frame.get("strategyCall", (frame.get("forecast") or {}).get("lateStint"))
    if late and (topic == "pit_reason" or topic == "defend" and late.get("kind","late").startswith(("cover","late")) or topic == "chase" and late.get("target")):
        return late["speech"]
    tyres = {"S":"softs","M":"mediums","H":"hards","I":"intermediates","W":"wets"}
    me = frame["cars"][frame["player"]]
    if topic == "exit_ahead":
        return exit_ahead_call(question, raw, frame)
    if topic == "condition":
        return tyre_condition(frame)
    if topic == "wear":
        return pit_reading(frame, "scheduleWear")
    if topic == "weather":
        return weather_call(frame.get("weather") or {})
    if topic == "next_stop":
        return plan_call(frame, next_only=True)
    if topic == "recommendation":
        return recommendation_reason(frame, labels=compared_plans(question))
    if topic == "clarify_stop":
        return "Say again. Are you asking when we pit?"
    if topic in ("chase", "defend"):
        return traffic_pace(frame, topic)
    if topic == "rejoin":
        exits = (frame.get("forecast") or {}).get("tyreExits")
        rank = exits[0]["position"] if exits else frame.get("boxNowPosition")
        if not frame.get("isRace") or frame.get("raceFinished") or me.get("pit") or me.get("retired") or not rank:
            return "We don't have a pit exit estimate yet."
        if exits and (other := exits[0].get("crossoverPosition")):
            return f"P{rank} if the undecided runners stay out. P{other} if they all switch for the conditions this lap."
        return f"We expect you to rejoin in P{rank} if you box now."
    if topic == "flag":
        return {"SC":"The safety car is out.", "VSC":"Virtual safety car is in effect.", "FORMATION":"We're on the formation lap.",
                "RED":"Red flag. The session is stopped.", "YELLOW":"Yellow flags are out.", "TRACK CLEAR":"The track is clear."}.get(
                    frame.get("flag"), "Track status is unavailable.")
    if topic == "pit_reason":
        return plan_call(frame, reason_only=True)
    if topic == "damage":
        values = frame.get("damagePercent")
        names = {"frontLeft":"left front wing", "frontRight":"right front wing", "rearWing":"rear wing",
                 "floor":"floor", "diffuser":"diffuser", "sidepod":"sidepod"}
        if not values or any(values.get(part) is None for part in names):
            return "Bodywork damage readings are unavailable."
        worst = max(names, key=values.__getitem__)
        if not values[worst]:
            return "No bodywork damage showing."
        return f"We're seeing damage on the {names[worst]}, {values[worst]} percent."
    if topic in ("selected", "A", "B", "C"):
        return plan_call(frame, topic)
    if topic == "position":
        return f"You're P{me['position']}." if me.get("position") else "Position unavailable."
    if topic == "lap":
        if not frame.get("lap"):
            return "Lap count unavailable."
        total = f" of {frame['totalLaps']}" if frame.get("isRace") and frame.get("totalLaps") else ""
        return f"You're on lap {frame['lap']}{total}."
    if topic == "tyres":
        compound = tyres.get(me.get("tyre"))
        if not compound:
            return "Tyre data unavailable."
        age = me.get("age")
        if age is None:
            return f"You're on {compound}. Tyre age unavailable."
        estimate = "about " if me.get("stintAge") else ""
        return f"You're on {compound}, {estimate}{age} {'lap' if age == 1 else 'laps'} old."
    if not frame["isRace"]:
        return None
    direction = -1 if topic == "ahead" else 1
    position = me["position"] + direction
    other = next((car for car in frame["cars"] if car["position"] == position), None)
    if not other:
        if position == 0:
            return "You're leading."
        return "No timing for the car behind." if direction == 1 else "No timing for the car ahead."
    entry = next((car for car in raw["cars"] if car["position"] == position), {})
    name = entry.get("name") or other["code"]
    if entry.get("name") and name.isupper():
        name = name.title()
    gap = (me if direction == -1 else other)["intervalMs"]
    side = "ahead" if direction == -1 else "behind"
    if gap is None:
        return english_line(f"{name} is {side}. Gap unavailable.") or f"The car {side} is in P{position}. Gap unavailable."
    seconds = f"{gap / 1000:.1f}"
    return english_line(f"{name}, {seconds} seconds {side}.") or f"The car {side} is {seconds} seconds away."


def confirm_displayed_plan(cmd, raw, frame, plan, held, *, sync=None):
    """Commit a current dashboard choice and submit its next tyre through the existing game sync."""
    if frame["mode"] == "grid":
        raise ValueError("스타트 후 피트 전략 사용 가능")
    label = cmd.get("planId") if cmd.get("planId") in ("A", "B", "C") else None
    rows = (frame.get("forecast") or {}).get("plans", [])
    matched_schedule = False
    if label and frame["mode"] == "race":
        row = next((p for p in rows if p["id"] == label and not p.get("codexExpired")), None)
        if not row or row.get("codexExpired"):
            raise ValueError("플랜이 변경됨 · 현재 플랜을 다시 선택해")
        if frame.get("directionMode") and not held:
            if not usable_direction(row) or connection_state(raw) != "Live" or raw.get("spectating") or raw.get("handoff") or frame["cars"][frame["player"]].get("pit"):
                raise ValueError("현재 이 방향으로 실행할 수 있는 일정이 없음")
            # The click authorises the direction; commit its latest priced schedule.
            cmd = {**cmd, "stops":row["stops"], "replaceFuture":True}
        matched_schedule = row["stops"] == cmd.get("stops")
    candidate = plan.confirm(cmd, 0 if frame["mode"] == "grid" else frame["lap"], frame["totalLaps"],
                             replace_future=cmd.get("replaceFuture") is True,
                             allow_final_lap=matched_schedule,
                             allow_no_stop=any(p.get("stops") == [] for p in rows))
    stock = frame["availableTyres"]
    if stock is not None and any(s["tyre"] not in stock for s in cmd["stops"]):
        raise ValueError("가용 타이어 세트 변경 · 다시 선택")
    car = next(c for c in raw["cars"] if c["slot"] == raw["player"])
    candidate = accepted(candidate, frame)
    if label and frame.get("directionMode") and not held and candidate.evidence is not None:
        candidate.evidence["direction"] = label
    if frame.get("automaticStrategy") and not held:
        history = frame.get("observedStints", [])
        start = COMPOUNDS.get(car["stints"][0][1]) if car.get("stints") else None
        candidate = Plan(start or plan.start,
                         tuple((s["lap"],s["tyre"]) for s in history) +
                         tuple(s for s in candidate.stops if s[0] >= frame["lap"]), candidate.evidence)
        candidate.evidence.update(automatic=True,direction=label or "A")
    app.state.advisor.commit(gp_key(raw, held), frame["session"], candidate,
                             decision=(frame["lap"], car["currentMs"], label))
    if not held:
        (sync or current_sync(app.state, force=True)).submit(raw, {**frame, "selectedPlan": label}, candidate)
    return candidate


def apply_direction_update(raw, frame, *, sync=None):
    if (not frame or not (frame.get("autoUpdate") or frame.get("stintCheckpoint")) or not frame.get("canPlan") or frame.get("paused")
            or frame.get("raceFinished") or frame["cars"][frame["player"]].get("pit")):
        return False
    label = frame.get("autoUpdate") or frame["activeDirection"]
    car = next((c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), None)
    if not car or frame["session"] != f'{raw["uid"]}/{raw["epoch"]}' or frame["lap"] != car["lap"]:
        return False
    plan, _ = app.state.advisor.selection(gp_key(raw,False),frame["session"],frame["lap"],car["currentMs"])
    if frame.get("automaticStrategy"):
        if "planRevision" in frame and frame["planRevision"] != app.state.advisor.revision:
            return False
        if (connection_state(raw) != "Live" or raw.get("handoff") or raw.get("spectating")
                or raw.get("paused") or car.get("pit") or frame.get("awaitingStint")):
            return False
        if plan and (plan.wire() != frame.get("plan") or
                     (plan.evidence or {}).get("direction") != frame.get("activeDirection")):
            return False
        seed = frame.get("openingPlan")
        if seed and (frame["lap"] != 1 or plan or car["pitStops"] or
                     COMPOUNDS.get(car.get("compound")) != seed["start"]):
            return False
        row = seed or next((r for r in (frame.get("forecast") or {}).get("plans", ()) if r["id"] == label), None)
        checkpoint = frame.get("stintCheckpoint") and not frame.get("autoUpdate")
        if not checkpoint and not seed and not usable_direction(row):
            return False
        history = frame.get("observedStints", [])
        priced_car = with_history(car,frame.get("restartServices"))
        start = COMPOUNDS.get(priced_car["stints"][0][1]) if priced_car.get("stints") else None
        if not start:
            start = plan.start if plan else frame["cars"][frame["player"]]["tyre"]
        if not start:
            return False
        stops = frame["acceptedStops"] if checkpoint else row["stops"]
        prior = tuple((s["lap"], s["tyre"]) for s in frame.get("acceptedStops") or ())
        future = tuple((s["lap"], s["tyre"]) for s in stops)
        if (not checkpoint and (frame.get("pitApproach") or {}).get("late")
                and future and future[0][0] == frame["lap"] and future[:1] != prior[:1]):
            return False
        candidate = accepted(Plan(start, tuple((s["lap"],s["tyre"]) for s in [*history,*stops])),frame)
        candidate.evidence["action"] = ("serviced" if checkpoint else "initial" if not plan else
                                        "renew" if is_rollover(prior, future, frame["lap"]) else "revise")
        candidate.evidence["replaces"] = frame.get("planRevision")
        candidate.evidence["weatherReview"] = frame.get("weatherReview")
        candidate.evidence["condition"] = frame.get("conditionalPit")
        candidate.evidence["shadow"] = frame.get("shadow")
        candidate.evidence["priorStops"] = frame.get("acceptedStops")
        candidate.evidence["priorServices"] = len(history)
        if frame.get("restartServices"):
            candidate.evidence["restartServices"] = frame["restartServices"]
        candidate.evidence["approach"] = frame.get("pitApproach")
        candidate.evidence.update(automatic=True,direction=label,requiredTyres=frame.get("requiredTyres",()))
        if seed:
            candidate.evidence["origin"] = seed["source"]
        if projection := frame.get("fuelProjection"):
            candidate.evidence["fuelProjection"] = projection
            candidate.evidence["estimatedFuelAtFinish"] = projection.get("fuelBalanceKg")
            if car.get("fuelStatusFresh", True):
                candidate.evidence["currentFuelKg"] = car.get("fuelKg")
        if not checkpoint:
            candidate.evidence["changeReason"] = frame.get("updateReason")
            candidate.evidence["metrics"]=frame.get("decisionMetrics")
            candidate.evidence["comparison"]=frame.get("decisionComparison")
            candidate.evidence["uncertainty"]=frame.get("strategyError")
            rivals=(frame.get("forecast") or {}).get("rivals",{})
            candidate.evidence["fittedLife"]=frame.get("fittedLife")
            if rivals:
                from live_timing import driver_codes
                codes=driver_codes(raw["cars"])
                candidate.evidence["rivalWindows"]=[
                    {"slot":c["slot"],"code":codes[c["slot"]],"window":window,
                     "completed":sum(end<255 for end,_ in c["stints"])}
                    for c in raw["cars"] if c.get("stints") and not c.get("pit")
                    and (window:=rivals.get(codes[c["slot"]],{}).get("window"))]
        if plan == candidate and (plan.evidence or {}).get("automatic") and (plan.evidence or {}).get("measuredStints") == len(history):
            return False
        app.state.advisor.commit(gp_key(raw,False),frame["session"],candidate,decision=(frame["lap"],car["currentMs"],label))
        app.state.advisor.reviewed_lap = lap_review_key(frame)
        if not checkpoint:
            pending = Plan(start,tuple((s["lap"],s["tyre"]) for s in stops))
            (sync or current_sync(app.state, force=True)).submit(
                raw, {**frame, "selectedPlan": label, "planRevision": app.state.advisor.revision}, pending)
        return True
    if not plan or (plan.evidence or {}).get("direction") != label:
        return False
    row = next((p for p in frame["forecast"]["plans"] if p["id"] == label), None)
    if not usable_direction(row) or row["stops"] == frame.get("acceptedStops"):
        return False
    if len(row["stops"]) > 8:
        return False
    confirm_displayed_plan({"planId":label, "start":plan.start, "stops":row["stops"], "replaceFuture":True},
                           raw, frame, plan, False, sync=sync)
    return True


def select_radio_plan(label, raw, frame, *, sync=None):
    rows = (frame.get("forecast") or {}).get("plans", [])
    row = next((p for p in rows if p["id"] == label and not p.get("codexExpired")), None)
    if not row or not frame["canPlan"] or frame["mode"] != "race" or raw.get("spectating"):
        return unavailable_plan(frame, label)
    saved = frame["plan"]
    plan = Plan(saved["start"], tuple((s["lap"], s["tyre"]) for s in saved["stops"]))
    future = [s for s in saved["stops"] if s["lap"] >= frame["lap"]]
    if (frame.get("selectedPlan") != label or row["stops"] != future
            or (frame.get("directionMode") and frame.get("activeDirection") != label)):
        cmd = {"planId": label, "start": saved["start"], "stops": row["stops"], "replaceFuture": True}
        confirm_displayed_plan(cmd, raw, frame, plan, False, sync=sync)
    else:
        (sync or current_sync(app.state, force=True)).ensure_next_tyre(raw, frame, plan)
    if isinstance(app.state.game_sync, NativeStrategyQueue):
        return app.state.game_sync.radio(label)
    return f"Plan {label} confirmed."


@app.post("/api/strategy-bridge/steam/radio/{label}")
async def steam_radio(request: Request, label: str, uid: str, epoch: int):
    sync, raw, car = steam_race(request)
    if label not in {"A", "B", "C"} or (str(raw["uid"]), raw["epoch"]) != (uid, epoch):
        raise HTTPException(409, "Race or command changed")
    identity = (uid, epoch, raw["player"], car["lap"])
    cached = getattr(app.state, "steam_radio_frame", None)
    if cached and cached[0] == identity and monotonic() - cached[1] < 0.5:
        frame = cached[2]
    else:
        advisor = AdvisorView(app.state.advisor, directions=True)
        try:
            await advisor.prepare(raw, app.state.record_dir, raw.get("recordingStartMs", time_ns() // 1_000_000))
            latest_sync, raw, car = steam_race(request)
            if latest_sync is not sync or identity != (str(raw["uid"]), raw["epoch"], raw["player"], car["lap"]):
                raise HTTPException(409, "Race changed during plan calculation")
            frame = advisor.render(raw, pit_ms=app.state.pit_ms)
        finally:
            advisor.reset()
    if not frame or frame["mode"] != "race" or not frame["canPlan"] or not any(
            r["id"] == label for r in (frame.get("forecast") or {}).get("plans", ())):
        raise HTTPException(409, "Requested race plan unavailable")
    try:
        select_radio_plan(label, raw, frame, sync=sync)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not sync.offer or sync.offer.label != label or sync.status not in ACTIVE_STRATEGY_STATES | {"ACCEPTED"}:
        raise HTTPException(409, "Strategy request unavailable")
    return Response(status_code=204)


@app.websocket("/ws/live")
async def live(socket: WebSocket):
    origin = socket.headers.get("origin")
    if origin and origin.split("://", 1)[-1] != socket.headers.get("host"):
        await socket.close(code=1008)
        return
    await socket.accept()
    queue: asyncio.Queue[str] = asyncio.Queue(64)
    app.state.live_subscribers.add(queue)
    plan = None
    session = None
    notice = ""
    last_predictions = None
    displayed = PlanDisplay()
    advisor = AdvisorView(app.state.advisor, directions=True)
    selected_label = None
    try:
        while True:
            raw = native_snapshot()
            status = connection_state(raw)
            held = bool(raw.get("handoff"))
            identity = (raw.get("uid"), raw.get("epoch"), held)
            if advisor.replay != held:
                advisor.reset()
                advisor = AdvisorView(app.state.advisor, replay=held, directions=True)
            if identity != session:
                plan, notice, session, selected_label = None, "", identity, None
            await advisor.prepare(raw,app.state.record_dir,raw.get("recordingStartMs",time_ns()//1_000_000))
            if held and plan is None:
                car = next((c for c in raw.get("cars", ()) if c["slot"] == raw.get("player")), None)
                if car:
                    plan, selected_label = app.state.advisor.restore_decision(
                        gp_key(raw, True), f'{raw["uid"]}/{raw["epoch"]}', car["lap"], car["currentMs"])
            replay_selection = plan if held and plan and (selected_label or plan.evidence or plan.stops) else None
            viewer = not held and not raw.get("spectating") and raw.get("sessionType") in (15, 16, 17, 19, 20)
            shared = published_frame(raw) if viewer else None
            frame = advisor.render(raw, pit_ms=app.state.pit_ms, replay_plan=replay_selection,
                                   replay_label=selected_label, viewer=viewer, published=shared)
            keys = [queue.get_nowait() for _ in range(queue.qsize())]
            if frame:
                player = frame["player"]
                driver = frame["cars"][player] if player >= 0 else {}
                if not held and raw.get("recordingId"):
                    frame["recordingId"] = raw["recordingId"]
                    # Display a measured-visit update only while in this pit lane.
                    # Never replace the race planner's pre-entry box-now price.
                    if (viewer and status == "Live" and driver.get("pit") and frame["mode"] == "race"
                            and not frame.get("raceFinished") and not frame.get("paused")):
                        estimate = app.state.advisor.trace.rejoin.in_lane(raw)
                        if estimate:
                            frame["laneForecast"] = estimate
                    if (viewer and status == "Live" and driver and not driver.get("pit")
                            and frame["mode"] == "race" and not frame.get("raceFinished")
                            and not frame.get("paused") and frame.get("acceptedStops")
                            and frame["acceptedStops"][0]["lap"] == frame["lap"]):
                        risk = app.state.advisor.trace.rejoin.delay_preview(raw)
                        if risk and risk["plusTwo"] > risk["normal"]:
                            frame["delayPreview"] = risk
                    if (status == "Live" and driver and frame["isRace"] and frame["mode"] == "race"
                            and not driver.get("pit") and not raw.get("spectating")):
                        frame["displayStamp"] = {"at":raw["timingMs"],"branch":raw["timingBranch"],"tick":raw["timingFrame"]}
                prediction_key = (identity,raw["player"],raw["spectating"],frame["mode"],frame["isRace"],
                                  driver.get("tyre"),driver.get("pit"))
                if status == "Live":
                    last_predictions = (prediction_key, frame["lap"], frame["forecast"], frame["boxNowPosition"], frame["serviceForecast"])
                elif not frame["forecast"] and last_predictions and last_predictions[0] == prediction_key:
                    _, frame["predictionLap"], frame["forecast"], frame["boxNowPosition"], frame["serviceForecast"] = last_predictions
                tyre = frame["cars"][player]["tyre"] if player >= 0 else None
                if tyre and viewer:
                    selected_label = frame.get("selectedPlan")
                    wire = frame.get("plan") or {}
                    plan = Plan(wire.get("start") or tyre, tuple((s["lap"],s["tyre"]) for s in wire.get("stops", ())))
                elif tyre and not held:
                    car = next(c for c in raw["cars"] if c["slot"]==raw["player"])
                    restored, selected_label = app.state.advisor.selection(gp_key(raw,False),frame["session"],frame["lap"],car["currentMs"])
                    plan = restored or Plan(start=tyre, stops=())
                elif tyre and plan is None:
                    plan = Plan(start=tyre, stops=())
                token = ("held/" if held else "") + f'{frame["session"]}:{frame["mode"]}:{frame["lap"]}'
                frame.update(token=token, selectedPlan=selected_label, plan=plan.wire() if plan else {"start":None,"stops":[]},
                             notice=notice,wheel={"keys":keys,"device":app.state.wheel.description(),"bindings":{}})
                if not held and raw.get("sessionType") in range(1,5) and not raw.get("spectating"):
                    frame["raceSim"] = app.state.race_sim.view(raw)
                sync = app.state.game_sync
                if viewer and isinstance(sync, RacePitSync):
                    state = sync.status(raw)
                    if state and state["revision"] == frame.get("planRevision"):
                        frame["pitExecution"] = state
                        frame["gameSync"] = sync.message
                else:
                    frame["gameSync"] = sync.observe(raw)
            else:
                last_predictions = None
            if not held and frame and status == "Live" and frame["isRace"]:
                identity_key = (str(raw["uid"]), raw["epoch"], raw["player"], frame["lap"])
                app.state.steam_radio_frame = (identity_key, monotonic(), frame)
            displayed.update(frame, raw)
            menu = None
            if not held and not frame and (fp := fp_input(raw)).get("fpMenu"):
                menu = {"session":f'{fp["uid"]}/{fp["epoch"]}',"sessionName":("FP1","FP2","FP3","Practice")[fp["sessionType"]-1],
                        "raceSim":app.state.race_sim.view(fp)}
            await socket.send_json({"status":status,"udp":udp_info(raw),"frame":frame,"wheelKeys":keys,"practiceMenu":menu})
            try:
                cmd = json.loads(await asyncio.wait_for(socket.receive_text(),timeout=.1))
                latest = native_snapshot()
                if isinstance(cmd, dict) and cmd.get("type") == "startRaceSim":
                    if held or latest.get("handoff") or latest.get("error"):
                        raise ValueError("Live practice telemetry required")
                    app.state.race_sim.arm(fp_input(latest), cmd.get("session"))
                    notice = ""
                    continue
                current = advisor.render(latest, pit_ms=app.state.pit_ms, replay_plan=replay_selection, replay_label=selected_label)
                if (not isinstance(cmd,dict) or cmd.get("type") != "confirm" or not frame or not current
                        or not plan or bool(latest.get("handoff")) != held or connection_state(latest)=="UDP error" or not current["canPlan"]
                        or cmd.get("token")!=frame["token"] or any(current[k]!=frame[k] for k in ("session","lap","mode"))):
                    raise ValueError("세션 또는 랩 변경 · 현재 상태에서 다시 선택")
                plan = confirm_displayed_plan(cmd, latest, current, plan, held)
                selected_label = cmd.get("planId") if cmd.get("planId") in ("A","B","C") else None
                notice = "녹화 시뮬레이션에 적용됨" if held else "대시보드 전략 적용됨"
            except TimeoutError:
                continue
            except (TypeError,ValueError) as exc:
                notice = str(exc)
    except WebSocketDisconnect:
        return
    finally:
        advisor.reset()
        app.state.live_subscribers.discard(queue)


@app.websocket("/ws/demo")
async def demo(socket: WebSocket):
    origin = socket.headers.get("origin")
    if origin and origin.split("://", 1)[-1] != socket.headers.get("host"):
        await socket.close(code=1008)
        return
    await socket.accept()
    plan = Plan()
    selected_label = None
    session = None
    queue: asyncio.Queue[str] = asyncio.Queue(64)
    app.state.subscribers.add(queue)
    path = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "f125manager/PitWall/wheel.json"
    try:
        bindings = json.loads(path.read_text(encoding="utf8")) if path.is_file() else {}
    except (OSError, ValueError):
        bindings = {}
    trends = ExitTrends()
    notice = ""
    try:
        while True:
            current, mode, elapsed = demo_phase(demo_elapsed())
            if session != current:
                plan, notice, selected_label = Plan(), "", None
            session = current
            frame = timing_snapshot(elapsed, mode, plan.start, plan.stops)
            frame["session"] = current
            trends.update(frame, elapsed)
            token = f"{session}:{frame['lap']}:{mode}"
            keys = [queue.get_nowait() for _ in range(queue.qsize())]
            await socket.send_json({**frame, "token": token, "plan": plan.wire(), "selectedPlan": selected_label, "notice": notice,
                                    "wheel": {"keys": keys, "device": app.state.wheel.description(),
                                              "bindings": bindings}})
            try:
                raw = await asyncio.wait_for(socket.receive_text(), timeout=.1)
            except TimeoutError:
                continue
            try:
                cmd = json.loads(raw)
                if not isinstance(cmd, dict) or cmd.get("token") != token:
                    raise ValueError("랩 변경 · 다시 선택")
                now_session, now_mode, now_offset = demo_phase(demo_elapsed())
                if (now_session, now_mode, int(now_offset / DURATION)) != (session, mode, int(elapsed / DURATION)):
                    raise ValueError("랩 변경 · 다시 선택")
                if cmd.get("type") == "confirm" and mode != "dnf":
                    plan = plan.confirm(cmd, frame["lap"])
                    selected_label = cmd.get("planId") if cmd.get("planId") in ("A","B","C") else None
                    notice = "전략 적용됨"
                else:
                    raise ValueError("지금 적용할 수 없음")
            except (ValueError, TypeError) as exc:
                notice = str(exc)
    except WebSocketDisconnect:
        return
    finally:
        app.state.subscribers.discard(queue)


if BUILD.is_dir():
    app.mount("/", StaticFiles(directory=BUILD, html=True), name="dashboard")

