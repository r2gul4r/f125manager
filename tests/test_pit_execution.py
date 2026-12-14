"""Live race consumers share a committed revision and one MFD operation."""

import asyncio
from time import monotonic
from types import SimpleNamespace

import pytest
from test_automatic_strategy import active, candidate, race, safety_car_window
from test_strategy_journal import raw
from test_strategy_radio import directed

import game_mfd
import server
from game_mfd import RacePitSync
from pit_approach import PitApproach
from race_strategy import AdvisorView, RacePlanStore, gp_key
from strategy_calls import apply_strategy
from voice.strategy_radio import race_call


def test_measured_entry_estimate_and_clearing_on_rewind():
    view = PitApproach()
    data = raw()
    car, other = data["cars"][:2]
    car.update(pit=False, speed=180, distance=4210)
    other.update(distance=4500, pit=False)
    assert view.observe(data, car)["source"] == "timing_line"
    data["timingFrame"] += 24
    other.update(distance=4510, pit=True)
    a = view.observe(data, car)
    assert a["samples"] == 1 and a["etaMs"] == 5800 and not a["late"]
    assert a == view.observe(data, car)
    car["distance"] = 4360
    assert view.observe(data, car)["late"]
    data["epoch"] += 1
    assert view.observe(data, car)["samples"] == 0
    car["speed"] = 0
    assert view.observe(data, car) is None


@pytest.mark.parametrize("flag", ["SC", "VSC"])
def test_new_opportunity_requires_notice_but_existing_instruction_survives(flag):
    plan = active(((13, "H"),))
    for late in (False, True):
        frame, _, _ = safety_car_window(flag)
        frame["pitApproach"] = {"late": late}
        apply_strategy(frame, plan)
        assert (frame.get("updateReason") == "neutral_pit") == (not late)
    frame, _, _ = safety_car_window(flag)
    frame["pitApproach"] = {"late": True}
    apply_strategy(frame, active(((10, "H"),)))
    assert not frame.get("autoUpdate") and not frame.get("pendingPitReview")


def test_dont_change_to_next_lap_while_entering_the_lane():
    frame = race(22, direction="A")
    frame.update(pitApproach={"late": True}, fittedLife=3)
    fc = frame["forecast"]
    fc.update(
        plans=[candidate("A", [(22, "H")], 90000), candidate("B", [(23, "H")], 93000)],
        basePlan=None,
        acceptedAvailable=True,
    )
    apply_strategy(frame, active(((25, "S"),)))
    assert frame["pendingPitReview"] and frame["entryDeferred"]
    assert "autoUpdate" not in frame


def test_immediate_rollover_is_a_reminder_and_finish_is_announced_once():
    def call(lap, stops, revision, **fields):
        return race_call(
            directed(
                lap, "C", stops, automaticStrategy=True, planRevision=revision, **fields
            )
        )

    previous = call(13, ((17, "H"),), 440)
    first = call(14, ((14, "H"),), 441)
    assert "Our plan has changed." in first.message(previous)[2]
    rolled = call(15, ((15, "H"),), 442)
    assert rolled.message(first)[2] == "Box this lap for hard tyres."
    assert rolled.revision == 442 and rolled.message(rolled) is None
    changed = call(16, ((16, "S"),), 443)
    assert "Our plan has changed." in changed.message(rolled)[2]
    served = call(17, ((16, "S"),), 444, remaining=[])
    assert "Stay out" in served.message(changed)[2]
    assert call(18, ((16, "S"),), 444, remaining=[]).message(served) is None
    assert "Final lap" in call(20, ((16, "S"),), 444, remaining=[]).message(served)[2]


def test_rewind_preserves_only_delivered_unchanged_plan_and_next_countdown():
    def call(epoch, lap, rev=5, uid="87", tyre="H"):
        return race_call(
            directed(
                lap,
                stops=((15, tyre),),
                automaticStrategy=True,
                session=f"{uid}/{epoch}",
                planRevision=rev,
            )
        )

    heard = call(1, 8)
    assert call(2, 8).message(heard) is None and call(3, 9).message(heard) is None
    assert call(3, 12).message(heard)[2] == "Box on lap 15 for hard tyres."
    assert call(2, 8, rev=6).message(heard)
    assert call(2, 8, tyre="S").message(heard)
    assert call(2, 8, uid="88").message(heard)
    assert call(2, 13).message(call(1, 14))
    assert call(2, 15).message(call(1, 14))[2] == "Box this lap for hard tyres."
    carried, message = call(2, 9).delivery(heard)
    assert message is None and carried.session == "87/2" and carried.lap == 8
    revision = call(2, 10, rev=6, tyre="S")
    assert (
        revision.message(carried)[2]
        == "Our plan has changed. Box on lap 15 for soft tyres."
    )
    assert call(3, 6).delivery(carried)[0] is carried
    assert call(2, 10, uid="88").delivery(carried)[0] is carried


def test_replayed_last_service_speaks_once_until_the_set_or_history_changes():
    def call(epoch, revision, lap=18, when=17, tyre="I", uid="87"):
        return race_call(
            directed(
                lap,
                stops=((when, tyre),),
                remaining=[],
                cars=[{"tyre": tyre}],
                observedStints=[{"lap": when, "tyre": tyre}],
                automaticStrategy=True,
                planRevision=revision,
                session=f"{uid}/{epoch}",
            )
        )

    first = call(12, 6)
    heard, msg = call(14, 7).delivery(first)
    assert first.message()[2] == "Stay out to the flag on the intermediate tyres."
    assert msg is None and heard.revision == 7
    assert call(15, 8).message(heard) is None
    assert call(15, 8, when=16).message(heard)
    assert call(15, 8, tyre="W").message(heard)
    assert call(15, 8, uid="88").message(heard)
    assert call(15, 8, lap=20).message(heard)[2].startswith("Final lap.")


def test_same_compound_service_waits_for_session_history_before_advancing():
    plan = active(((5, "M"), (14, "H")))
    frame = race(5, tyre="M", direction="A")
    frame["cars"][0]["pitStops"] = 1
    frame["stintHistoryReady"] = True
    apply_strategy(frame, plan)
    assert frame["awaitingStint"] and "autoUpdate" not in frame
    data = raw()
    data["ageMs"] = 0
    car = data["cars"][0]
    car.update(stints=[(255, 17)], lap=5, pitStops=1, pit=False, result=2, compound=17)
    sync = RacePitSync(lambda: data, send=None)
    sync.session = (data["uid"], data["epoch"])
    sync.stops = list(plan.stops)
    sync.automatic = True
    sync.observe(data)
    assert sync.completed == 0 and sync.fitted is None
    car["stints"] = [(4, 17), (255, 17)]
    sync.observe(data)
    assert sync.completed == 1 and sync.stops == [(14, "H")] and sync.fitted == "M"
    next_frame = race(6, [(5, "M")], "M", "A")
    next_frame["forecast"]["acceptedAvailable"] = True
    apply_strategy(next_frame, plan)
    assert "awaitingStint" not in next_frame and next_frame.get("stintCheckpoint")


def test_missed_first_stop_cannot_select_second_tyre_or_call_a_stale_lap():
    frame = directed(
        11, stops=((10, "S"), (18, "H")), automaticStrategy=True, planRevision=7
    )
    data = raw()
    data["ageMs"] = 0
    data["cars"][0].update(pit=False, result=2, lap=11, pitStops=0)
    sync = RacePitSync(lambda: data, send=None)
    sync.ensure_next_tyre(data, frame, SimpleNamespace(stops=[(10, "S"), (18, "H")]))
    assert sync.status(data) is None and not sync.stops
    assert race_call(frame) is None
    frame["acceptedStops"][0]["lap"] = 11
    assert "this lap" in race_call(frame).message()[2]


def test_projected_rain_does_not_repeat_box_or_preselect_intermediates():
    schedule = ((15, "I"),)
    previous = None
    data = raw()
    data["ageMs"] = 0
    data["cars"][0].update(pit=False, result=2, lap=14, pitStops=0)
    sync = RacePitSync(lambda: data, send=None)
    for n in (14, 15, 16):
        frame = race(n, direction="A")
        frame["forecast"].update(rainFromLap=n + 2, acceptedAvailable=True)
        apply_strategy(frame, active(schedule))
        assert not frame.get("autoUpdate")
        assert frame["rainWatch"] == {"lap": n + 2, "tyre": "I"}
        if n >= 15:
            assert frame["pendingPitReview"]
        request = directed(
            n,
            stops=schedule,
            automaticStrategy=True,
            rainWatch=frame["rainWatch"],
            pendingPitReview=n >= 15,
            planRevision=5,
        )
        call = race_call(request)
        if previous is None:
            assert call.message()[2] == "Stay out."
            previous = call
        else:
            assert call.message(previous) is None
        plan = SimpleNamespace(stops=schedule)
        sync.submit(data, request, plan)
        sync.ensure_next_tyre(data, request, plan)
        assert not sync.stops and sync.task is None
    confirmed = directed(16, stops=((16, "I"),), automaticStrategy=True, planRevision=6)
    assert "Box this lap" in race_call(confirmed).message(previous)[2]
    assert "Box this lap" in race_call(confirmed).message(call)[2]


def test_repeat_flashbacks_do_not_repeat_a_rain_hold_or_silence_a_real_box_call():
    def ask(epoch, lap=13, uid="42", revision=8):
        return race_call(
            directed(
                lap,
                stops=((15, "I"),),
                automaticStrategy=True,
                session=f"{uid}/{epoch}",
                rainWatch={"lap": lap + 3, "tyre": "I"},
                planRevision=revision,
            )
        )

    heard = ask(1)
    assert heard.message()[2] == "Stay out."
    for epoch in range(2, 7):
        heard, message = ask(epoch).delivery(heard)
        assert message is None and heard.session == f"42/{epoch}"
    assert ask(7, lap=14).message(heard) is None
    assert ask(7, lap=12).message(heard)
    assert ask(7, uid="43").message(heard)
    assert ask(7, revision=9).message(heard)
    actual = directed(
        13, session="42/6", stops=((13, "I"),), automaticStrategy=True, planRevision=9
    )
    assert race_call(actual).message(heard)[2] == "Box this lap for intermediate tyres."


def test_dry_weather_without_an_eta_does_not_commit_to_a_wet_set():
    frame = race(13, direction="A")
    frame.update(weather={"surface": "Dry"}, forecast=None)
    apply_strategy(frame, active(((15, "I"),)))
    assert frame["rainWatch"] == {"lap": None, "tyre": "I"}
    assert "pendingCrossover" not in frame
    frame = race(15, direction="A")
    frame["fittedLife"] = 2
    frame["forecast"].update(rainFromLap=19, acceptedAvailable=True)
    apply_strategy(frame, active(((15, "I"),)))
    assert "pendingCrossover" not in frame


def test_rain_watch_must_yield_to_grip_loss_or_an_actual_crossover():
    for state in ({"measuredWearLife": 0}, {"fittedLife": 1}, {"flag": "RED"}):
        frame = race(15, direction="A")
        frame.update(state)
        frame["forecast"].update(rainFromLap=17, acceptedAvailable=True)
        apply_strategy(frame, active(((15, "I"),)))
        assert not frame.get("rainWatch")


def test_no_pending_operation_when_the_last_stop_is_served_in_the_lane():
    data = raw()
    data["ageMs"] = 0
    data["cars"][0].update(pit=True, result=2, lap=14)
    frame = directed(14, automaticStrategy=True, planRevision=2)
    sync = RacePitSync(lambda: data, send=None)
    sync.submit(data, frame, SimpleNamespace(stops=[]))
    assert sync.status(data)["phase"] == "idle"
    assert sync.status(data)["target"] is None and sync.task is None


def test_retry_is_bounded_and_lap_only_change_does_not_resend(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(game_mfd, "monotonic", lambda: clock[0])
    data = raw()
    data["ageMs"] = 0
    car = data["cars"][0]
    car.update(lap=14, result=2, pit=False, pitStops=0)
    frame = directed(14, automaticStrategy=True, planRevision=42)
    plan = SimpleNamespace(stops=[(15, "H")])
    sent = []

    async def send(tyre, valid):
        assert valid()
        sent.append(tyre)
        if tyre == "H":
            raise ValueError("read failed")

    sync = RacePitSync(lambda: data, send)

    async def run():
        sync.submit(data, frame, plan)
        await sync.task
        assert sync.status(data)["phase"] == "failed"
        plan.stops = [(16, "H")]
        frame["planRevision"] = 43
        sync.submit(data, frame, plan)
        assert sync.status(data)["revision"] == 43 and sent == ["H"]
        clock[0] += 4
        # Queue and displayed plan must refer to the same stop before retry.
        sync.ensure_next_tyre(data, frame, plan)
        assert sync.attempts == 1
        frame["acceptedStops"] = [{"lap": 16, "tyre": "H"}]
        for flag in ("paused", "spectating", "handoff"):
            sync.ensure_next_tyre({**data, flag: True}, frame, plan)
            assert sent == ["H"]
        for _ in range(5):
            sync.ensure_next_tyre(data, frame, plan)
            await sync.task
            clock[0] += 5
        assert sent == ["H", "H"] and sync.failed
        plan.stops = [(16, "S")]
        sync.submit(data, frame, plan)
        await sync.task
        assert sent == ["H", "H", "S"] and sync.status(data)["phase"] == "confirmed"
        car.update(pitStops=1, compound=18)
        sync.observe(data)
        assert (
            sync.status(data)["phase"] == "different"
            and sync.status(data)["fitted"] == "H"
        )

    asyncio.run(run())


def test_viewer_cannot_advance_timeline_or_consume_review(tmp_path, monkeypatch):
    data = raw()
    store = RacePlanStore(tmp_path)
    me = data["cars"][0]
    assert store.timeline.accept(store, data, me)
    store.commit(
        gp_key(data, False), "87/1", active(((13, "H"),)), decision=(1, 0, "A")
    )
    revision = store.revision
    snapshot = {
        "lap": 30,
        "player": 0,
        "session": "87/1",
        "isRace": True,
        "automaticStrategy": True,
        "cars": [{"tyre": "M"}],
        "planRevision": revision,
        "acceptedStops": [{"lap": 13, "tyre": "H"}],
    }
    monkeypatch.setattr(
        "race_strategy.live_frame",
        lambda *a, **kw: {k: v for k, v in snapshot.items() if k != "acceptedStops"},
    )
    monkeypatch.setattr(server.app.state, "advisor", store, raising=False)
    monkeypatch.setattr(
        server.app.state,
        "radio_snapshot",
        (server.radio_context(data), monotonic(), snapshot),
        raising=False,
    )
    for _ in range(2):
        result = AdvisorView(store, directions=True).render(
            data, viewer=True, published=server.published_frame(data)
        )
        assert result["acceptedStops"] == snapshot["acceptedStops"]
        assert result["planRevision"] == revision and store.reviewed_lap is None
    assert server.published_frame({**data, "weather": 5}) is None
    assert server.published_frame({**data, "safety": 1}) is None
    assert server.published_frame({**data, "timingBranch": 55}) is None
    data["epoch"] = 2
    AdvisorView(store, directions=True).render(data, viewer=True)
    assert store.timeline.latest == (87, 1, 9000) and store.revision == revision
