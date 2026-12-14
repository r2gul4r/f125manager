"""Render the built 800x480 DDU with an isolated sample websocket, never the player's live input."""

import json
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright


def check(output, preview=None):
    root = Path(__file__).resolve().parents[1]
    output.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=root / "web/dist")
    ) as http:
        Thread(target=http.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome")
                page = browser.new_page(viewport={"width": 800, "height": 480})
                state = {
                    "phase": "complete",
                    "canStart": True,
                    "compound": "M",
                    "lapsUsed": 2,
                    "total": 3,
                    "kgPerLap": 1.45,
                    "paceMs": 98200,
                    "wearPct": 3.1,
                    "points": [
                        {
                            "lap": i,
                            "used": i > 1,
                            "fuel": None if i == 1 else 1.5 - i * 0.02,
                            "ms": 98000 + 100 * i,
                            "life": 100 - 3 * i,
                        }
                        for i in (1, 2, 3)
                    ],
                }

                def wire(socket):
                    def send():
                        socket.send(
                            json.dumps(
                                {
                                    "status": "Waiting for timing",
                                    "frame": None,
                                    "wheelKeys": [],
                                    "practiceMenu": {
                                        "session": "1/1",
                                        "sessionName": "FP1",
                                        "raceSim": state,
                                    },
                                }
                            )
                        )

                    def receive(command):
                        assert json.loads(command) == {
                            "type": "startRaceSim",
                            "session": "1/1",
                        }
                        state.update(phase="armed", canStart=False)
                        send()

                    socket.on_message(receive)
                    send()

                page.route("http://127.0.0.1:8888/**", lambda route: route.abort())
                page.route_web_socket("**/ws/live", wire)
                page.goto(f"http://127.0.0.1:{http.server_port}/?display=ddu")
                expect(page.get_by_text("Laps used", exact=True)).to_be_visible()
                for tab, title in [
                    ("Fuel", "Fuel Burn per Lap"),
                    ("Pace", "Lap Pace"),
                    ("Tyres", "Tyre Life"),
                ]:
                    page.get_by_role("button", name=tab, exact=True).click()
                    expect(
                        page.get_by_role("img", name=title + " by lap")
                    ).to_be_visible()
                page.screenshot(path=output / "ddu.png")
                if preview:
                    page.route("**/api/ddu/tyre-life*", lambda r: r.fulfill(json={
                        "session":["1",1],"phase":"weekend","source":"weekend","chart":preview
                    }))
                    page.keyboard.press("]")
                    expect(page.get_by_text("Race preview",exact=True)).to_be_visible()
                    expect(page.locator(".life-stock")).to_contain_text("Soft")
                    expect(page.locator(".life-chart polygon")).to_have_count(len(preview["segments"]))
                    with page.expect_request(lambda r: "soft_wear=5" in r.url):
                        page.keyboard.press("ArrowRight")
                    with page.expect_request(lambda r: "soft_wear=" not in r.url and "/api/ddu/tyre-life" in r.url):
                        page.keyboard.press("ArrowLeft")
                    page.screenshot(path=output / "weekend-preview.png")
                    page.keyboard.press("[")
                page.get_by_role("button", name="Start Race Sim").click()
                expect(
                    page.get_by_role("button", name="Awaiting pit exit")
                ).to_be_disabled()
                browser.close()
        finally:
            http.shutdown()


if __name__ == "__main__":
    check(Path("output/practice-race-sim-live"),
          json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")) if len(sys.argv)>1 else None)
