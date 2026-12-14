"""Run a real pre-entry forecast through the live handler and the offline DDU.

python tests/delay_ui_smoke.py TRIAL DESTINATION
Only the 400 ms history feeds the plan. Recorded scoring rows select a positive
display case and verify it. No actual MFD command, UDP listener or in-game input.
"""

import argparse
import asyncio
import csv
import json
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

import exit_live_smoke
import strategy_replay as runner
from playwright.sync_api import expect, sync_playwright

import f125_core
import server
from practice_sim import player
from race_strategy import RacePlanStore

ROOT = Path(__file__).resolve().parents[1]


class PreEntry(exit_live_smoke.Checks):
    eligible = None
    next_frame = None
    expired = False

    async def accept(self):
        game = server.app.state.game_sync
        # Roll the plan forward from the beginning. No replayed decision or
        # post-entry time is ever copied into the plan.
        for t in range(0, max(0, self.entry // 400 * 400 - 6000), 400):
            game.elapsed = t
            raw = self.stream.advance(t)
            if not player(raw) or raw.get("paused") or raw.get("spectating"):
                continue
            if raw.get("sessionType") not in runner.RACES:
                continue
            raw["ageMs"] = 0
            if not self.view.weekend:
                runner.seed(self.view, raw, self.start, self.stream.pit_loss_ms)
            game.observe(raw)
            frame = self.view.render(raw, pit_ms=self.stream.pit_loss_ms)
            if not frame:
                continue
            if frame.get("autoUpdate") or frame.get("stintCheckpoint"):
                frame = self.view.render(raw, pit_ms=self.stream.pit_loss_ms)
                if server.apply_direction_update(raw, frame, sync=game):
                    frame = self.view.render(raw, pit_ms=self.stream.pit_loss_ms)
            server.reconcile_next_tyre(game, raw, frame)
        await super().accept()

    async def send_json(self, payload):
        await super().send_json(payload)
        frame = payload["frame"]
        risk = frame.get("delayPreview")
        if payload["status"] != "Live" or player(self.raw)["pit"]:
            assert not risk
            if frame.get("laneForecast") and not self.next_frame:
                self.next_frame = json.loads(json.dumps(frame))
            return
        if risk:
            assert self.t < self.entry and risk["tick"] <= self.raw["timingFrame"]
            assert risk["lap"] == frame["lap"] == frame["acceptedStops"][0]["lap"]
            assert risk["plusTwo"] > risk["normal"]
            probes = self.store.trace.rejoin.latest_exit["delayRisk"]["probes"]
            assert (risk["normal"], risk["plusTwo"]) == (probes[0][0], probes[2][0])
            exits = (frame.get("forecast") or {}).get("tyreExits") or []
            if (
                exits
                and not exits[0].get("crossoverPosition")
                and (exits[0]["position"] == risk["normal"])
            ):
                self.eligible = json.loads(json.dumps(frame, allow_nan=False))

    async def receive_text(self):
        if self.eligible and not self.expired:
            self.expired = True
            self.raw = dict(self.raw, ageMs=3000)
            raise TimeoutError
        # Also check stale delivery after pit service in the parent class.
        if self.expired and self.had_stale and not self.seen:
            self.had_stale = False
        await super().receive_text()


def table(path):
    with path.open(encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


async def capture(trial):
    prices = table(trial / "rejoin/delay/visits.csv")
    releases = {
        (r["id"], r["entryMs"]): r
        for r in table(trial / "rejoin/exit/visits.csv")
        if r["phase"] == "released"
    }
    for v in prices:
        row = releases.get((v["id"], v["entryMs"]))
        if (
            not row
            or v["horizonMs"] != "0"
            or not v["rank0"]
            or (v["rank0"] != v["native"] or int(v["rank2000"]) <= int(v["rank0"]))
        ):
            continue
        run = json.loads((trial / (v["id"] + ".json")).read_bytes())
        plans = [
            c["stops"]
            for c in run["commits"]
            if c["t"] <= int(v["t"]) and c["epoch"] == int(v["epoch"])
        ]
        if not plans or not plans[-1] or plans[-1][0]["lap"] != int(v["lap"]):
            continue
        source = runner.audit.LIB / v["id"]
        stream = f125_core.Replay.for_validation(source)
        with TemporaryDirectory() as temp:
            store = RacePlanStore(temp)
            state = SimpleNamespace(
                record_dir=Path(temp),
                advisor=store,
                game_sync=runner.ReplayPitSync(),
                live_subscribers=set(),
                pit_ms=stream.pit_loss_ms,
                wheel=SimpleNamespace(description=dict),
                udp_address="offline",
            )
            with patch.object(server.app, "state", state):
                check = PreEntry(source, store, stream, row)
                await check.verify()
                if check.eligible and check.next_frame:
                    assert check.expired
                    print(v["id"], check.eligible["delayPreview"], flush=True)
                    return check.eligible, check.next_frame
    raise AssertionError("No recorded this-lap plan with a worse +2 s exit")


def verify(base, dest, prior, lane):
    dest.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 800, "height": 480})
        sockets, errors, commands = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def emit(snapshot, keys=()):
            packet = {**snapshot, "wheel": {**snapshot["wheel"], "keys": keys}}
            sockets[0].send(json.dumps(packet))

        def connect(ws):
            sockets.append(ws)
            ws.on_message(lambda command: commands.append(command))
            emit(prior)

        page.route("http://127.0.0.1:8888/**", lambda r: r.abort())
        page.route_web_socket("**/ws/demo", connect)
        page.goto(base + "/?display=ddu&source=demo")
        expect(page.locator(".ddu")).to_have_attribute("data-screen", "f1")
        emit(prior, ["udp/2"])
        label = page.get_by_label("Pit delay scenario")
        risk = prior["delayPreview"]
        expect(label).to_have_text(f"If +2s · P{risk['plusTwo']}")
        expect(label).to_be_visible()
        expect(page.locator(".rejoin-summary b")).to_have_text(f"P{risk['normal']}")
        assert label.evaluate("""e => {
            const r = e.getBoundingClientRect();
            const p = e.parentElement.getBoundingClientRect();
            return r.left >= p.left - 1 && r.right <= Math.min(p.right, innerWidth) + 1 &&
                r.top >= p.top - 1 && r.bottom <= Math.min(p.bottom, innerHeight) + 1 &&
                e.scrollWidth <= e.clientWidth + 1;
        }""")
        page.screenshot(path=dest / "pre-entry.png")
        # Perturb the display inputs separately to check the negative gates.
        for override in [
            {"paused": True},
            {"flag": "RED"},
            {"raceFinished": True},
            {"delayPreview": None},
            {"delayPreview": dict(risk, lap=risk["lap"] - 1)},
            {
                "delayPreview": dict(
                    risk, normal=risk["normal"] + 1, plusTwo=risk["plusTwo"] + 1
                )
            },
            {"delayPreview": dict(risk, plusTwo=risk["normal"])},
            {"acceptedStops": [{"lap": prior["lap"] + 1, "tyre": "H"}]},
        ]:
            emit({**prior, **override})
            expect(label).to_have_count(0)
            emit(prior)
            expect(label).to_be_visible()
        emit(lane)
        expect(label).to_have_count(0)
        expect(page.get_by_label("Live pit exit estimate")).to_be_visible()
        page.screenshot(path=dest / "in-lane.png")
        assert not errors and not commands, (errors, commands)
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    pair = asyncio.run(capture(args.trial))
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=ROOT / "web/dist")
    ) as http:
        Thread(target=http.serve_forever, daemon=True).start()
        try:
            verify(f"http://127.0.0.1:{http.server_port}", args.destination, *pair)
        finally:
            http.shutdown()
    print(
        "Live preview, stale gate, eight negative cases and in-lane transition passed."
    )
