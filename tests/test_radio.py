"""UDP 3's spoken turn routes observations, radio and strategy separately and publishes validated choices to open views."""

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from test_live_udp import packets

import f125_core
import gp_advisor
import server
from game_mfd import RacePitSync
from gp_advisor import AdvisorView, GpAdvisor


def test_voice_selects_only_an_available_current_race_plan(monkeypatch, tmp_path):
    raw = {"format":2026, "track":3, "uid":1234, "epoch":0, "player":0, "cars":[{"slot":0, "currentMs":400}]}
    service = GpAdvisor(tmp_path)
    submitted = []
    monkeypatch.setattr(server.app.state, "advisor", service, raising=False)
    monkeypatch.setattr(server.app.state, "game_sync", SimpleNamespace(submit=lambda r, f, p: submitted.append(p)), raising=False)
    row = {"id":"A", "stops":[{"lap":11, "tyre":"H"}, {"lap":27, "tyre":"S"}], "codexExpired":True}
    frame = {"mode":"race", "canPlan":True, "lap":10, "totalLaps":27, "session":"1234/0",
             "forecast":{"plans":[row]}, "plan":{"start":"M", "stops":[]}, "availableTyres":["H","S"]}
    assert "unavailable" in server.select_radio_plan("A", raw, frame)
    row["codexExpired"] = False
    assert "unavailable" in server.select_radio_plan("B", raw, frame)
    assert not submitted
    assert server.select_radio_plan("A", raw, frame) == "Plan A confirmed."
    assert submitted[0].wire()["stops"] == row["stops"]


def test_same_radio_plan_retries_failed_mfd_without_recommitting(monkeypatch):
    sent = []
    async def send(tyre, valid):
        assert valid()
        sent.append(tyre)
        if len(sent) == 1:
            raise ValueError("판독 실패")

    raw = {"uid":1234, "epoch":0, "ageMs":0, "player":0,
           "cars":[{"slot":0, "result":2, "pit":False, "pitStops":1, "lap":25}]}
    stops = [{"lap":26, "tyre":"S"}]
    frame = {"mode":"race", "isRace":True, "lap":25, "canPlan":True, "selectedPlan":"B",
             "forecast":{"plans":[{"id":"B", "stops":stops}]}, "plan":{"start":"M", "stops":stops}}
    sync = RacePitSync(lambda: raw, send)
    monkeypatch.setattr(server.app.state, "game_sync", sync, raising=False)
    async def run():
        sync.submit(raw, frame, server.Plan("M", ((26, "S"),)))
        await sync.task
        assert sync.failed
        for _ in range(2):
            assert server.select_radio_plan("B", raw, frame) == "Plan B confirmed."
            await sync.task
        assert not sync.failed and sent == ["S", "S"]
    asyncio.run(run())


def test_why_refers_to_the_previous_answer_even_if_timing_recovers(monkeypatch, tmp_path):
    raw = {"uid":123, "epoch":0, "format":2026, "track":3, "ageMs":0, "cars":[{"position":1}]}
    frame = {"player":0, "cars":[{}], "session":"123/0", "lap":20, "forecastWait":"Waiting for timing gaps"}
    service = GpAdvisor(tmp_path)
    monkeypatch.setattr(server.app.state, "advisor", service, raising=False)

    async def turn(question):
        return (await gp_advisor.live_radio({"key":"fixture", "session":"123/0", "question":question}, raw, frame, active=lambda: True))["speech"]

    async def exercise():
        assert "Which call" in await turn("Why?")
        assert "waiting for fresh timing gaps" in await turn("Set Plan A")
        frame.update(lap=21, forecastWait=None)
        assert await turn("Y.") == "I didn't have the timing gaps needed to calculate that plan."
        gp = gp_advisor.gp_key(raw, False)
        await service.record_timing_answer(gp, 21, "driver in front", "Gasly, two seconds ahead.")

        async def explain(gp, frame, stamp, *, radio):
            assert radio["driverQuestion"] == "Why?" and radio["heardQuestion"] == "왜?"
            assert radio["followUpTo"] == {"lap":21, "question":"driver in front", "speech":"Gasly, two seconds ahead."}
            return {"speech":"That's the measured gap."}

        monkeypatch.setattr(service, "propose", explain)
        assert await turn("왜?") == "That's the measured gap."

    asyncio.run(exercise())


def test_radio_follow_up_and_revision(monkeypatch, tmp_path):
    import socket
    import time

    receiver = f125_core.UdpReceiver("127.0.0.1", 0, tmp_path, 20000)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            for p in packets(2026).values():
                sender.sendto(p, ("127.0.0.1", receiver.port))
        until = time.monotonic() + 3
        while receiver.snapshot()["accepted"] < 7 and time.monotonic() < until:
            time.sleep(0.01)
        raw = receiver.snapshot()
    finally:
        receiver.close()
    raw["ageMs"] = 0
    raw["damagePercent"] = {"frontLeft":7, "frontRight":0, "rearWing":3, "floor":2, "diffuser":4, "sidepod":0}
    service = GpAdvisor(tmp_path)
    monkeypatch.setattr(server.app.state, "advisor", service, raising=False)
    monkeypatch.setattr(server.app.state, "pit_ms", 20000, raising=False)
    mic = SimpleNamespace(turn_key="fixture")
    monkeypatch.setattr(server, "native_snapshot", lambda: raw)
    screen = AdvisorView(service)
    frame = screen.render(raw)
    gp = gp_advisor.gp_key(raw, False)
    with closing(sqlite3.connect(service.path)) as db, db:
        db.execute("INSERT INTO gp VALUES(?,?,?)", ("radio/" + gp, "missing-radio", 1))
    picks = {
        k: {"lap": n, "tyre": "H", "reason": "fixture"}
        for k, n in zip("ABC", (26, 24, 28))
    }
    observations = []
    project_assignments = []

    async def assign_project(sdk, opts, thread_id=None):
        thread = await sdk.thread_start(**opts)
        project_assignments.append(thread.id)
        return thread

    monkeypatch.setattr(gp_advisor, "project_radio_thread", assign_project)

    class SDK:
        def __init__(self, config):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def thread_start(self, **opts):
            assert gp_advisor.ENGINEER_PERSONA in opts["developer_instructions"]
            self.id = "radio" if gp_advisor.RADIO_INSTRUCTIONS in opts["developer_instructions"] else "strategy"
            if self.id == "radio":
                assert opts["cwd"].endswith("radio-sessions")
                assert "Race radio telemetry map" in opts["developer_instructions"]
            return self

        async def thread_resume(self, ident, **opts):
            assert gp_advisor.ENGINEER_PERSONA in opts["developer_instructions"]
            if ident == "missing-radio":
                raise gp_advisor.InvalidRequestError(-32600, "no rollout found for thread id missing-radio")
            self.id = ident
            if ident == "radio" and len(observations) == 1:
                raise gp_advisor.InvalidRequestError(-32600, "thread radio already has an active writer")
            return self

        async def thread_fork(self, ident, **opts):
            assert ident == "radio" and opts["ephemeral"] is True
            self.id = "temporary"
            return self

        async def run(self, prompt, **opts):
            facts = json.loads(prompt)
            observations.append(facts)
            assert facts["damagePercent"] == raw["damagePercent"]
            assert "frontWingDamagePercentLeftRight" not in facts
            assert facts["canRevise"] and facts["field"] and facts["predictedPitExits"]
            if self.id == "strategy":
                assert opts["model"] != gp_advisor.RADIO_MODEL
                assert facts["requestedPlans"] == list("ABC")
                assert facts["displayedAlternatives"] and facts["strategyRequest"]
                reply = picks
            else:
                fields = [dict(zip(facts["fieldColumns"], row, strict=True)) for row in facts["field"]]
                assert any(car["code"] == facts["playerCode"] for car in fields)
                assert len(facts["predictedPitExits"][0]) == len(facts["pitExitColumns"])
                assert opts["model"] == "gpt-6-luna" and opts["effort"].value == "low"
                assert "English" in facts["spokenReplyLanguage"]
                question = facts["driverQuestion"].lower()
                if question == "late":
                    mic.turn_key = None
                request = "Revise all three plans" if "revise" in question or question == "late" else None
                why_call = "decision to box" in question
                basis = "schedule" if why_call else None
                if why_call and "wear figure" in question:
                    basis = "scheduleWear"
                if "recommendation rationale" in question:
                    basis = "recommendation"
                reply = {"speech":"Box because of tyre wear." if why_call else "Copy.", "strategyRequest":request,
                         "pitExplanation":basis}
            return SimpleNamespace(error=None, final_response=json.dumps(reply))

    monkeypatch.setattr(gp_advisor, "AsyncCodex", SDK)

    def turn(q):
        return gp_advisor.live_radio({"type":"radio", "key":"fixture", "session":frame["session"],
                                  "question":q, "wingDamage":[10,0]}, raw, screen.render(raw), active=lambda: mic.turn_key == "fixture")

    async def exercise():
        direct = await turn("driver in front, driver in front,")
        assert "ahead" in direct["speech"]
        assert "mediums, 6 laps old" in (await turn("내 타이어 몇 랩 썼어?"))["speech"]
        assert (await turn("나 몇 등이야?"))["speech"] == "You're P2."
        assert "lap 7" in (await turn("what lap are we on?"))["speech"]
        assert (await turn("플랜 A가 뭐야?"))["speech"].startswith("Plan A. Medium to ")
        assert not observations
        assert await turn("What if we stay out?") == {"speech":"Copy."}
        assert observations[0]["recentRadioExchanges"][0]["speech"] == direct["speech"]
        baseline = screen.render(raw)["forecast"]["plans"]
        assert "advisor" not in screen.render(raw)
        assert await turn("Then revise our plans around that.") == {"speech":"Checking the strategy."}
        assert "advisor" not in screen.render(raw)
        assert (await turn("Please revise the plans again."))["speech"] == "The strategy update is already in progress."
        assert len(service.planning_tasks) == 1
        assert (await turn("driver behind"))["speech"]
        await next(iter(service.planning_tasks.values()))
        updated = screen.render(raw)
        assert "advisor" not in updated
        assert updated["forecast"]["plans"] == baseline
        assert not service.saved_plan(gp_advisor.gp_key(raw, False), frame["session"])
        assert (await turn("Talk me through the decision to box."))["speech"] == "No plan selected."
        assert (await turn("Explain the decision to box and give me the wear figure."))["speech"] == (
            "No plan selected. " + gp_advisor.pit_reading(updated, "scheduleWear")
        )
        assert (await turn("What's the recommendation rationale?"))["speech"] == gp_advisor.recommendation_reason(updated)
        with pytest.raises(ValueError, match="expired"):
            await turn("late")
        assert "advisor" not in screen.render(raw)

    asyncio.run(exercise())
    assert project_assignments == ["radio"]
    with closing(service.radio_store()) as db:
        assert db.execute("SELECT gp,thread FROM threads").fetchall() == [(gp, "radio")]
        assert db.execute("SELECT question FROM exchanges WHERE thread IS NULL ORDER BY rowid LIMIT 1").fetchone() == ("driver in front, driver in front,",)
        assert db.execute("SELECT question,speech FROM exchanges WHERE thread IS NOT NULL ORDER BY rowid LIMIT 1").fetchone() == (
            "What if we stay out?", "Copy."
        )
