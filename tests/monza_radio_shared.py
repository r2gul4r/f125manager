"""Run with the 27-lap Monza race directory after building web/dist. No cloud or game writes."""

import asyncio
import json
import os
import re
import socket
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

import uvicorn
from playwright.sync_api import expect, sync_playwright
from websockets.sync.client import connect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
import server
from voice.strategy_radio import strategy_message


def verify(source):
    raw = f125_core.Replay(source).advance(938795)
    raw.update(
        ageMs=0, paused=False, recordingStartMs=int(source.name.split("-")[0]) // 1000
    )
    with (
        TemporaryDirectory() as directory,
        socket.socket() as listener,
        patch.dict(
            os.environ,
            {
                "F125_RECORDING_DIR": directory,
                "F125_RADIO_SESSION_DIR": directory,
                "F125_UDP_PORT": "0",
                "F125_PRACTICE_SAVE_DIR": directory,
                "F125_HANDOFF_RECORDING": "",
            },
        ),
        patch.object(server, "native_snapshot", return_value=raw),
    ):
        listener.bind(("127.0.0.1", 0))
        base = f"127.0.0.1:{listener.getsockname()[1]}"
        app = uvicorn.Server(uvicorn.Config(server.app, log_level="warning"))
        thread = threading.Thread(
            target=lambda: asyncio.run(app.serve(sockets=[listener]))
        )
        thread.start()
        try:
            deadline = monotonic() + 10
            while not app.started and monotonic() < deadline:
                sleep(0.05)
            assert app.started
            state = server.app.state
            state.record_dir = source.parent
            with (
                patch.object(state.game_sync, "submit"),
                sync_playwright() as pw,
            ):
                browser = pw.chromium.launch(channel="chrome", headless=True)
                page = browser.new_page(viewport={"width": 1920, "height": 1080})
                page.goto("http://" + base)
                page.get_by_role("button", name="My Race", exact=True).click()
                with connect("ws://" + base + "/ws/live", proxy=None) as ws:
                    json.loads(ws.recv())
                    expect(page.get_by_text("Car damage", exact=True)).to_have_count(0)
                    expect(page.get_by_text("FP race-pace runs", exact=True)).to_have_count(0)
                    expect(page.get_by_role("button", name=re.compile("^Plan A ·"))).to_be_disabled()
                    for label in ("B", "C"):
                        page.get_by_role(
                            "button", name=re.compile("^Plan " + label + " ·")
                        ).click()
                        expect(page.get_by_label("Selected strategy")).to_contain_text(
                            "Plan " + label
                        )
                        for _ in range(40):
                            frame = json.loads(ws.recv(timeout=10))["frame"]
                            if frame["selectedPlan"] == label:
                                break
                        assert frame["selectedPlan"] == frame["activeDirection"] == label
                        assert frame["acceptedStops"]
                        message = strategy_message(frame)
                        assert message and "tyres." in message[2]
                        print(message[2])
                        stop = frame["plan"]["stops"][0]
                        expect(page.get_by_label("Selected strategy")).to_contain_text(
                            "L" + str(stop["lap"])
                        )
                        assert list(frame["damagePercent"].values()) == [0] * 6
                        fp = frame["practiceEvidence"]
                        assert fp["playerLaps"] > 0 and fp["fieldLaps"] > 0
                        assert any(metric["paceMs"] for metric in fp["tyres"].values())
                        print(
                            label,
                            frame["plan"]["stops"],
                            frame["damagePercent"],
                            fp["playerLaps"],
                            fp["fieldLaps"],
                        )
                browser.close()
        finally:
            app.should_exit = True
            thread.join(10)


if __name__ == "__main__":
    verify(Path(sys.argv[1]).resolve())
