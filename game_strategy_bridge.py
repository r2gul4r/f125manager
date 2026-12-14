"""An opt-in handoff from a confirmed dashboard plan to a native game proposal."""

from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response

from game_mfd import RacePitSync
from swofty_session import marker_owner, steam_bridge_owner

router = APIRouter(prefix="/api/strategy-bridge")
CAPABILITY = "swofty-auto-v1"
ACTIVE = {"WAITING", "CLAIMED", "PREPARED", "MENU_REQUESTED", "MENU_UNAVAILABLE", "WAIT_NEW_PROPOSAL", "OFFERED"}
TEXT = {
    "WAITING": "다음 게임 전략 제안 대기",
    "CLAIMED": "게임 전략 제안 준비 중",
    "PREPARED": "게임 제안 감지 · MFD에 전달할 일정 준비됨",
    "MENU_REQUESTED": "게임에 전략 선택 메뉴 열기 요청 · MFD 판독 대기",
    "MENU_UNAVAILABLE": "게임 무전에서 전략 선택 메뉴를 아직 열 수 없음",
    "WAIT_NEW_PROPOSAL": "게임이 수락 전 후보를 교체함 · 다음 제안 대기",
    "OFFERED": "게임 제안 목록에 일정 반영 · 화면 표시 미확인",
    "ACCEPTED": "드라이버 수락 · 게임 애드온에서 일정 일치 확인",
    "REJECTED": "게임 전략 미적용",
    "HUD_REJECTED": "게임 MFD의 타이어 규칙 검사에서 앱 일정 거절",
    "EXPIRED": "게임 전략 요청 만료",
}


@dataclass(frozen=True)
class Offer:
    id: str
    uid: str
    epoch: int
    player: int
    lap: int
    total: int
    pit_stops: int
    label: str
    stops: tuple[tuple[int, str], ...]

    def wire(self, lap):
        stops = ",".join(f"{at}:{tyre}" for at, tyre in self.stops) or "-"
        return (f"F125PLAN/1 {self.id} {self.uid} {self.epoch} {self.player} "
                f"{lap} {self.total} {self.label} {stops}\n")


class NativeStrategyQueue:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.offer = None
        self.status = "IDLE"
        self.reason = ""
        self.last_poll = None

    @staticmethod
    def player(raw):
        return next((car for car in raw.get("cars", ()) if car["slot"] == raw.get("player")), None)

    @staticmethod
    def fresh(raw):
        age = raw.get("ageMs")
        return not raw.get("error") and age is not None and 0 <= age <= 2000

    def expire(self, reason):
        self.status, self.reason = "EXPIRED", reason

    def submit(self, raw, frame, plan):
        # Any new real selection supersedes the old lease, even if this one cannot be offered.
        if raw.get("handoff") or not frame["isRace"]:
            return
        car = self.player(raw)
        if (not self.fresh(raw) or frame["mode"] != "race" or raw.get("paused") or raw.get("spectating")
                or not car or car["result"] != 2 or car["pit"]):
            self.offer = None
            self.expire("주행 중 플랜을 다시 확정해")
            return
        stops = tuple(stop for stop in plan.stops if stop[0] >= frame["lap"])
        label = frame.get("selectedPlan") or "-"
        old = self.offer
        if (old and self.status in ACTIVE | {"ACCEPTED"} and old.uid == str(raw["uid"]) and old.epoch == raw["epoch"]
                and old.player == raw["player"] and old.pit_stops == car["pitStops"] and old.label == label
                and old.total == frame["totalLaps"] and old.stops == stops and frame["lap"] >= old.lap):
            return
        self.offer = Offer(uuid4().hex, str(raw["uid"]), raw["epoch"], raw["player"], frame["lap"],
                           frame["totalLaps"], car["pitStops"], label, stops)
        self.status = "WAITING"
        self.reason = ""

    def ensure_next_tyre(self, raw, frame, plan):
        # Repeating the radio call while a genuine offer is pending must keep its receipt valid.
        self.refresh(raw)
        self.submit(raw, frame, plan)  # submit deduplicates the same live schedule.

    def refresh(self, raw):
        offer = self.offer
        if offer is None:
            return None
        if self.status in ACTIVE - {"WAITING"} and self.last_poll is not None and monotonic() - self.last_poll > 10:
            self.expire("애드온 응답 중단 · 게임 상태 확인 후 플랜을 다시 확정해")
            return None
        if raw.get("handoff") or (raw.get("uid") and (str(raw["uid"]), raw.get("epoch")) != (offer.uid, offer.epoch)):
            self.expire("레이스 세션 변경")
            return None
        if not self.fresh(raw) or raw.get("paused"):
            return None
        car = self.player(raw)
        if (raw.get("player") != offer.player or raw.get("spectating") or not car or car["result"] != 2
                or raw.get("totalLaps") != offer.total):
            self.expire("차량 또는 레이스 상태 변경")
            return None
        if self.status in ACTIVE and (car["pit"] or car["pitStops"] != offer.pit_stops or car["lap"] < offer.lap
                                      or (offer.stops and car["lap"] > offer.stops[0][0])):
            self.expire("피트 일정 변경 또는 경과")
            return None
        return car

    def poll(self, raw):
        car = self.refresh(raw)
        self.last_poll = monotonic()
        if self.status not in ACTIVE:
            return Response(status_code=204)
        if car is None:
            return Response(status_code=503)
        return Response(self.offer.wire(car["lap"]), media_type="text/plain", headers={"Cache-Control": "no-store"})

    def receipt(self, raw, request_id, status, player, lap, total):
        car = self.refresh(raw)
        offer = self.offer
        if not offer or offer.id != request_id:
            raise ValueError("Superseded strategy request")
        if status not in TEXT or status == "WAITING":
            raise ValueError("Unknown native strategy status")
        if status == self.status and status not in ACTIVE:
            return
        if not car or self.status not in ACTIVE:
            raise ValueError("Game context changed")
        if status == "CLAIMED" and (player, lap, total) != (offer.player, car["lap"], offer.total):
            raise ValueError("Native player, lap or race length differs")
        prepared = {"PREPARED", "MENU_REQUESTED", "MENU_UNAVAILABLE"}
        previous = {"CLAIMED":{"WAITING"}, "PREPARED":{"CLAIMED", "WAIT_NEW_PROPOSAL", *prepared},
                    "MENU_REQUESTED":{"PREPARED", "MENU_UNAVAILABLE"}, "MENU_UNAVAILABLE":{"PREPARED"},
                    "WAIT_NEW_PROPOSAL":prepared, "HUD_REJECTED":prepared,
                    "OFFERED":{"CLAIMED", *prepared}, "ACCEPTED":{"OFFERED"}}
        if status in previous and self.status != status and self.status not in previous[status]:
            raise ValueError("Out-of-order strategy acknowledgement")
        self.status = status

    def observe(self, raw):
        self.refresh(raw)
        if self.status == "IDLE":
            return ""
        info = [TEXT[self.status]]
        if self.reason:
            info.append(self.reason)
        if self.status in ACTIVE and (self.last_poll is None or monotonic() - self.last_poll > 3):
            info.append("애드온 연결 대기")
        if window := raw.get("gamePitWindow"):
            info.append(f"게임 UDP 피트 윈도우 L{window[0]}–{window[1]}")
        return " · ".join(info)

    def radio(self, label):
        if self.status == "ACCEPTED":
            return f"Plan {label} accepted in game."
        if self.status == "OFFERED":
            return f"Plan {label} is in the game's proposal list."
        if self.status == "MENU_REQUESTED":
            return f"Plan {label}. Strategy menu requested."
        if self.status in ACTIVE:
            return f"Plan {label} queued for the next game strategy offer."
        return f"Plan {label} saved. Game strategy unavailable."


class StrategyModes:
    """Select one backend on the server event loop. A new launcher gets a new queue."""

    def __init__(self, mode, directory, snapshot, owner=marker_owner):
        if mode not in ("auto", "mfd", "swofty"):
            raise ValueError("F125_GAME_STRATEGY_MODE must be auto, mfd or swofty")
        self.mode = mode
        self.marker_path = (directory / "swofty-runtime.json").resolve()
        self.snapshot = snapshot
        self.marker_owner = owner
        self.owner = object()  # Force initial selection, including the ordinary no-marker case.
        self.next_check = 0.0

    def live_owner(self):
        if self.mode == "auto":
            return self.marker_owner(self.marker_path) or steam_bridge_owner()
        return "explicit" if self.mode == "swofty" else None

    def allow_mfd(self):
        return self.live_owner() is None

    def refresh(self, state, force=False):
        now = monotonic()
        if not force and now < self.next_check:
            return
        self.next_check = now + 0.35
        owner = self.live_owner()
        if owner == self.owner:
            return
        previous = getattr(state, "game_sync", None)
        if isinstance(previous, RacePitSync):
            previous.cancel()
        elif isinstance(previous, NativeStrategyQueue):
            previous.expire("게임 전략 연결 종료")
        self.owner = owner
        state.game_sync = NativeStrategyQueue(self.snapshot) if owner is not None else RacePitSync(
            self.snapshot, enabled=self.allow_mfd)


def current_sync(state, force=False):
    if modes := getattr(state, "strategy_modes", None):
        modes.refresh(state, force)
    return state.game_sync


def local_sync(request):
    if not request.client or request.client.host not in {"127.0.0.1", "::1"} or request.headers.get("origin"):
        raise HTTPException(403, "Loopback addon requests only")
    sync = current_sync(request.app.state, force=True)
    return sync if isinstance(sync, NativeStrategyQueue) else None


def steam_mode(modes):
    owner = getattr(modes, "owner", None)
    return isinstance(owner, tuple) and owner[:1] == ("steam",)


def steam_race(request):
    sync = local_sync(request)
    if not sync or not steam_mode(getattr(request.app.state, "strategy_modes", None)):
        raise HTTPException(409, "Offline Steam strategy DLL unavailable")
    raw = sync.snapshot()
    car = sync.player(raw)
    if (not sync.fresh(raw) or not raw.get("uid") or raw.get("sessionType") not in (15, 16, 17, 19, 20)
            or raw.get("handoff") or raw.get("spectating") or raw.get("paused") or not car
            or car["result"] != 2 or car["pit"] or not 1 <= car["lap"] <= raw["totalLaps"] <= 255):
        raise HTTPException(409, "Waiting for live player race telemetry")
    return sync, raw, car


@router.get("/steam/context")
async def steam_context(request: Request):
    _, raw, car = steam_race(request)
    wire = f'{raw["uid"]} {raw["epoch"]} {raw["player"]} {car["lap"]} {raw["totalLaps"]}\n'
    return Response(wire, media_type="text/plain", headers={"Cache-Control": "no-store"})


@router.get("/next")
async def next_offer(request: Request):
    sync = local_sync(request)
    return sync.poll(sync.snapshot()) if sync else Response(status_code=204)


@router.get("/status")
async def bridge_status(request: Request):
    sync = local_sync(request)
    modes = getattr(request.app.state, "strategy_modes", None)
    metadata = {"capability": CAPABILITY, "markerPath": str(modes.marker_path) if modes else None}
    if sync is None:
        return {**metadata, "mode": "mfd"}
    raw = sync.snapshot()
    message = sync.observe(raw)
    offer = sync.offer
    return {**metadata, "mode": "steam" if steam_mode(modes) else "swofty", "status": sync.status, "message": message,
            "connected": sync.last_poll is not None and monotonic() - sync.last_poll <= 3,
            "id": offer.id if offer else None, "uid": offer.uid if offer else None,
            "label": offer.label if offer else None, "stops": offer.stops if offer else None,
            "gamePitWindow": raw.get("gamePitWindow")}


@router.post("/{request_id}/{status}")
async def record_receipt(request: Request, request_id: str, status: str,
                         player: int | None = None, lap: int | None = None, total: int | None = None):
    sync = local_sync(request)
    if not sync:
        raise HTTPException(409, "Native strategy mode disabled")
    try:
        sync.receipt(sync.snapshot(), request_id, status, player, lap, total)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return Response(status_code=204)
