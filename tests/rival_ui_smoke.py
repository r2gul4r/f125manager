"""Use a recorded Brazilian GP frame with no live game inputs."""

import json
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
from live_timing import live_frame


def assert_ddu_fits(page):
    assert page.locator(".ddu-info").evaluate(
        "el=>el.scrollHeight<=el.clientHeight && el.scrollWidth<=el.clientWidth"
    )
    assert page.locator(".pace-line strong, .rival-plan b").evaluate_all(
        """els => els.every(el => {
            const s = getComputedStyle(el)
            return parseFloat(s.fontSize) >= 20 &&
                el.scrollWidth <= el.clientWidth + 1 &&
                el.offsetHeight <= parseFloat(s.lineHeight) + 1
        })"""
    )
    fits = page.locator(".pace-line").evaluate_all(
        """rows => rows.every(row => {
            const fits = selectors => {
                const boxes = selectors.map(s => row.querySelector(s)?.getBoundingClientRect()).filter(Boolean)
                return boxes.every((box, i) => box.right <= row.getBoundingClientRect().right &&
                    (!i || boxes[i-1].right+3 <= box.left))
            }
            return fits(['.pace-opponent', '.ddu-pace-delta', '.rival-plan span']) &&
                fits(['strong', '.rival-plan b'])
        })"""
    )
    assert fits, page.locator(
        ".pace-opponent, .ddu-pace-delta, .rival-plan span, .pace-line strong, .rival-plan b"
    ).evaluate_all(
        "els=>els.map(el=>[el.innerText, el.getBoundingClientRect().left, el.getBoundingClientRect().right])"
    )


def check():
    name = "1794977637763338-799e724e4f04ba22"
    reader = f125_core.Replay(Path("data/recordings") / name)
    frame = live_frame(reader.advance(630000))
    frame.update(
        token="replay",
        wheelKeys=[],
        plan={"start": None, "stops": []},
        selectedPlan=None,
    )
    dest = Path("output/rival-audit")
    dest.mkdir(exist_ok=True, parents=True)
    with (
        ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory="web/dist")
        ) as http,
        sync_playwright() as pw,
    ):
        Thread(target=http.serve_forever, daemon=True).start()
        try:
            browser = pw.chromium.launch(channel="chrome")
            for ddu, w, h in [(False, 1920, 1080), (True, 800, 480)]:
                page = browser.new_page(viewport={"width": w, "height": h})
                errors = []
                page.on("pageerror", lambda e, log=errors: log.append(str(e)))
                data = json.dumps(
                    {
                        "status": "Live" if ddu else "Replay",
                        "frame": frame,
                        "udp": None,
                        "wheelKeys": [],
                    }
                )
                sockets = []

                def connect(ws, message=data, clients=sockets):
                    clients.append(ws)
                    ws.send(message)

                page.route_web_socket("**/ws/**", connect)
                page.route("**/api/**", lambda r: r.fulfill(json={}))
                page.route("http://127.0.0.1:8888/**", lambda r: r.abort())
                page.goto(
                    f"http://127.0.0.1:{http.server_port}/?"
                    + ("display=ddu" if ddu else "replay=" + name)
                )
                if ddu:
                    expect(page.locator(".ddu")).to_have_attribute("data-screen", "f1")
                    page.keyboard.press("[")
                else:
                    page.get_by_role("button", name="My Race", exact=True).click()
                page.evaluate("document.fonts.ready")
                page.screenshot(path=dest / f"rivals-{w}.png")
                print(errors, page.locator(".rival-estimate").all_inner_texts())
                assert not errors
                if ddu:
                    expect(page.locator(".rival-estimate")).to_have_count(0)
                    deltas = page.locator(".ddu-pace-delta")
                    expect(deltas).to_have_text(["−0.9s/lap", "−0.6s/lap"])
                    expect(page.locator('[data-pace="slower"]')).to_have_count(2)
                    expect(page.locator(".pace-line strong")).to_have_text(
                        ["Within 1s", "1s in ~4 laps"]
                    )
                    expect(page.locator(".rival-plan b")).to_have_text(
                        ["Pit L16", "Pit L15"]
                    )
                    expect(page.locator(".rival-plan span")).to_have_text(
                        ["1 stop", "1 stop"]
                    )
                    assert_ddu_fits(page)
                else:
                    expect(page.locator(".ddu-pace-delta")).to_have_count(0)
                    expect(page.locator(".rival-estimate")).to_have_count(
                        2, timeout=4000
                    )
                expect(page.locator(".rival-plan")).to_have_count(2)
                assert page.locator(".tyre-summary").first.evaluate(
                    "e=>e.getBoundingClientRect().bottom<=innerHeight+1"
                )
                for line in page.locator(".rival-estimate").all():
                    assert "Within 3 laps" in line.inner_text()
                    assert line.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
                if ddu:
                    later = live_frame(reader.advance(780000))
                    assert all(
                        p["sampleLaps"] == 3 for p in later["lapAnalysis"].values()
                    )
                    later.update(
                        token="replay",
                        wheelKeys=[],
                        plan=frame["plan"],
                        selectedPlan=None,
                    )
                    sockets[0].send(json.dumps(dict(json.loads(data), frame=later)))
                    expect(deltas).to_have_text(["−0.3s/lap", "+0.2s/lap"])
                    expect(deltas.last).to_have_attribute("data-pace", "faster")
                    assert_ddu_fits(page)
                    page.screenshot(path=dest / "pace-l10.png")
                    # Exercise width limits with synthetic variations on the recorded frame.
                    packet = json.loads(data)
                    variant = packet["frame"]
                    estimates = variant["forecast"]["rivals"]
                    estimates["COR"].update(nextPitLap=None, expectedStops=0)
                    estimates["VER"].update(nextPitLap=100, expectedStops=2)
                    variant["lapAnalysis"]["chase"].update(deltaMs=350)
                    variant["lapAnalysis"]["defend"].update(deltaMs=-10300)
                    sockets[0].send(json.dumps(packet))
                    expect(deltas).to_have_text(["+0.4s/lap", "+10.3s/lap"])
                    assert_ddu_fits(page)
                    variant["lapAnalysis"]["chase"].update(deltaMs=-49)
                    variant["lapAnalysis"]["defend"].update(
                        sampleLaps=0, deltaMs=0, laps=None
                    )
                    sockets[0].send(json.dumps(packet))
                    expect(deltas).to_have_text(["0.0s/lap"])
                    expect(deltas).to_have_attribute("data-pace", "even")
                    variant["lapAnalysis"]["chase"]["laps"] = None
                    variant["lapAnalysis"]["defend"] = None
                    sockets[0].send(json.dumps(packet))
                    expect(page.locator(".rival-plan b")).to_have_text(
                        ["Stay out", "Pit L100"]
                    )
                    expect(page.locator(".pace-line strong")).to_have_text(
                        ["Gap opening", "No pace yet"]
                    )
                    assert_ddu_fits(page)
                    variant.update(forecast=None, analysis=None, lapAnalysis=None)
                    sockets[0].send(json.dumps(packet))
                    expect(page.locator(".rival-plan")).to_have_count(0)
                    expect(deltas).to_have_count(0)
                    expect(page.locator(".pace-line strong")).to_have_text(
                        ["Awaiting pace data"] * 2
                    )
                    assert_ddu_fits(page)
                assert not errors
                page.close()
            browser.close()
        finally:
            http.shutdown()


if __name__ == "__main__":
    check()
