"""Replay a real plan switch through both DDU feeds, then test the built app."""

import argparse
import asyncio
import json
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import strategy_replay as runner
from playwright.sync_api import expect, sync_playwright
from strategy_evidence_smoke import ROOT, weighted_sample

server = runner.audit.server


def capture(replays, *, sample=None):
    row, index, price = sample or weighted_sample(replays)
    revision = row["review"]["changes"][index]["revision"]
    commit = next(c for c in row["commits"] if c["revision"] == revision)
    source = runner.audit.LIB / row["id"]
    render = runner.audit.AdvisorView.render
    ticks = runner.ticks
    samples = {}

    def observe(view, raw, **kwargs):
        frame = render(view, raw, **kwargs)
        if not frame or frame.get("planRevision") != revision:
            return frame
        key = "switch" if frame["lap"] == commit["lap"] else "later"
        if key in samples or frame.get("pendingPitReview"):
            return frame
        if key == "switch" and frame.get("planChangeReason") != "position_gain":
            return frame
        state = SimpleNamespace(
            grid_lock=asyncio.Lock(), grid_advisor=view, advisor=view.service,
            radio_snapshot=(server.radio_context(raw), monotonic(), frame),
            record_dir=source.parent, pit_ms=kwargs["pit_ms"],
            udp=SimpleNamespace(snapshot=lambda: raw), handoff=None,
        )
        with patch.object(server.app, "state", state), patch.object(view, "prepare", new=AsyncMock()):
            chart = asyncio.run(server.ddu_tyre_life())
            viewer = render(view, raw, **kwargs, viewer=True, published=server.published_frame(raw))
        assert viewer["planRevision"] == chart["chart"]["revision"] == revision
        assert viewer["decisionDisplay"] == chart["chart"]["decisionDisplay"]
        if key == "switch":
            assert viewer["acceptedStops"] == commit["stops"]
            display = viewer["decisionDisplay"]
            assert display["previous"] == commit["comparison"]["holdStops"]
            assert display["average"] == price["attackRank"]
            assert all(v == price[k] for k, v in display["expected"].items())
            assert not viewer.get("decisionComparison")
            assert not chart["chart"].get("carried")
        else:
            assert not (viewer.get("decisionDisplay") or {}).get("previous")
        samples[key] = chart, viewer
        return frame

    stop = commit["t"] + 125_000
    with patch.object(runner, "ticks", lambda end: ticks(min(end, stop))), patch.object(
        runner.audit.AdvisorView, "render", observe
    ):
        short = runner.replay(source / "manifest.json")
    assert not short["errors"] and short["model"] == row["model"]
    assert short["manifest"] == row["manifest"]
    assert json.loads(json.dumps(next(c for c in short["commits"] if c["revision"] == revision))) == commit
    assert "switch" in samples
    # The normal end-to-end test needs both laps. An explicitly selected
    # recording may have ended before the first lap following the switch.
    if sample is None:
        assert "later" in samples
    print("Recorded switch", row["id"], revision, samples["switch"][1]["decisionDisplay"])
    return samples


def fits(page, selector):
    assert page.locator(selector).evaluate("""node => {
      const rect=node.getBoundingClientRect()
      return rect.left>=-1 && rect.top>=-1 && rect.bottom<=innerHeight+1 &&
        rect.right<=innerWidth+1 && node.scrollWidth<=node.clientWidth+1 &&
        node.scrollHeight<=node.clientHeight+1
    }"""), selector


def check(base, samples, dest):
    chart, frame = samples["switch"]
    display = frame["decisionDisplay"]
    price = display["expected"]
    average = f"P{price['attackRank']:.2f}"
    finish = f"P{int(price['attackRank'] + .5)}"
    gain = f"+{price['gain']:.2f}"
    lap = frame["lap"]
    sockets, errors, commands = [], [], []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 800, "height": 480})
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.route("**/api/ddu/tyre-life*", lambda r: r.fulfill(json=chart))
        # Keep this entirely offline. Only the app's overlay is under test.
        page.route("http://127.0.0.1:8888/**", lambda r: r.abort())

        def send(*keys, **changes):
            packet = dict(frame, wheel={"keys": list(keys)}, **changes)
            sockets[0].send(json.dumps({"status": "Replay", "frame": packet, "udp": {}}))

        def connect(ws):
            sockets.append(ws)
            ws.on_message(lambda data: commands.append(json.loads(data)))
            send()

        page.route_web_socket("**/ws/live", connect)
        page.goto(base + "/?display=ddu")
        call = page.get_by_label("Driving pit call")
        expect(call.locator("small")).to_have_text(gain + " POS")
        page.evaluate("document.fonts.ready")
        call.screenshot(path=dest / "notice.png")
        send("udp/2")
        header = page.get_by_label("Selected strategy")
        expect(header.locator(".plan-finish strong")).to_have_text(finish)
        expect(header).to_contain_text("Est. finish")
        expect(header).to_contain_text("L" + str(frame["acceptedStops"][0]["lap"]))
        expect(header).not_to_contain_text(average)
        me = frame["cars"][frame["player"]]
        track = page.get_by_label("On track", exact=True)
        expect(track.locator(".order-strip b")).to_have_text(f"P{me['position']}")
        expect(track).to_contain_text(f"Lap {lap}")
        next_lap = frame["acceptedStops"][0]["lap"]
        exit_estimate = frame["forecast"]["tyreExits"][next_lap - (frame.get("predictionLap") or lap)]
        rejoin = page.get_by_label("Pit exit forecast")
        expect(rejoin.locator(".order-strip b")).to_have_text(f"P{exit_estimate['position']}")
        expect(rejoin).to_contain_text(f"Lap {next_lap}")
        for i, side in enumerate(("ahead", "behind")):
            other = next((c for c in frame["cars"] if c["position"] == me["position"] + 2 * i - 1), None)
            if other and not other.get("retired"):
                interval = (other if i else me)["intervalMs"]
                row = track.locator(".order-pair").nth(i)
                expect(row).to_contain_text(other["code"])
                if interval is not None:
                    expect(row.locator("strong")).to_have_text(f"{interval / 1000:.3f}s")
            code = exit_estimate["after" if i else "before"]
            if code and (ms := exit_estimate.get(side + "GapMs")) is not None:
                row = rejoin.locator(".order-pair").nth(i)
                expect(row).to_contain_text(code)
                expect(row.locator("strong")).to_have_text(f"{ms / 1000:.3f}s")
        higher = int(100 * price["gainProbability"] + .5)
        through = int(100 * (price["gainProbability"] + price["sameProbability"]) + .5)
        odds = [f"{higher}%", f"{through - higher}%", f"{100 - through}%"]
        expect(page.locator(".decision-outcomes b")).to_have_text(odds)
        decision = page.locator(".ddu-decision")
        expect(decision).to_contain_text("Plan changed")
        expect(decision).to_contain_text("Finish odds")
        expect(decision).not_to_contain_text(re.compile(r"\d+\.\d+ pos|After error"))
        if len(display["previous"]) == len(frame["acceptedStops"]) == 1 and display["previous"][0]["lap"] != next_lap:
            expect(decision).to_contain_text(f"vs. L{display['previous'][0]['lap']} stop")
        expect(page.locator(".plan-table")).to_have_count(0)
        send("udp/9")
        expect(page.locator(".plan-table")).to_be_visible()
        expect(header.get_by_label("Projected finish target").locator("strong")).to_have_text(finish)
        page.screenshot(path=dest / "plans.png")
        send("udp/4")
        expect(page.locator(".ddu-decision")).to_be_visible()

        def capture_screen(name, selector):
            page.evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
            fits(page, selector)
            page.screenshot(path=dest / f"{name}-800.png")

        capture_screen("strategy", ".ddu-decisions")
        for part in (".plan-band", ".order-compare", ".order-panel.projected", ".ddu-decision", ".finish-odds"):
            fits(page, part)
        assert track.bounding_box()["x"] < rejoin.bounding_box()["x"]
        assert header.bounding_box()["y"] < track.bounding_box()["y"] < decision.bounding_box()["y"]
        # A rejected alternative and a committed change have different baselines.
        send(acceptedStops=display["previous"], decisionDisplay={"lap": lap, "average": price["holdRank"]},
             holdReason="inside_error", decisionComparison={"holdStops": display["previous"],
             "attackStops": frame["acceptedStops"], "expected": price})
        expect(decision).to_contain_text("Plan held")
        expect(decision).to_contain_text("Alt. odds")
        expect(decision).to_contain_text("vs. active plan")
        expect(page.locator(".decision-outcomes b")).to_have_text(odds)
        capture_screen("held", ".ddu-decisions")
        send(decisionDisplay={**display, "expected": {**price, "gainProbability": 2}})
        expect(decision).to_contain_text("Plan changed")
        expect(page.locator(".decision-outcomes")).to_have_count(0)
        send()
        expect(page.locator(".decision-outcomes b")).to_have_text(odds)
        send("udp/2")
        expect(page.locator(".life-expected")).to_contain_text(average)
        expect(page.locator(".life-detail")).to_contain_text("Loss")
        expect(page.locator(".life-context .life-limit")).to_contain_text("limit")
        capture_screen("life", ".life-layout")
        send("udp/2")
        expect(page.locator(".rival-window").first).to_contain_text("Window")
        capture_screen("info", ".ddu-info")
        send("udp/2")
        expect(call).to_be_visible()
        # Keep the two-second connection watchdog live. A stale dashboard
        # hiding the entire overlay is not evidence of an expiring reason.
        for _ in range(16):
            send()
            page.wait_for_timeout(400)
        expect(call).to_be_visible()
        expect(call.locator("small")).to_have_count(0)
        send()
        expect(call).not_to_contain_text("POS")
        send("udp/2", pendingPitReview=True)
        expect(header).to_contain_text("Checking pit strategy")
        expect(page.locator(".decision-outcomes")).to_have_count(0)
        send(acceptedStops=[], decisionDisplay=None, planChangeReason=None, acceptedFinishPosition=8)
        expect(header).to_contain_text("Stay out")
        expect(header).to_contain_text("Central est.")
        expect(header).not_to_contain_text(average)
        expect(rejoin).to_contain_text("No pit planned")
        expect(rejoin.locator(".order-pair")).to_have_count(0)
        send(lap=lap + 1)
        expect(track).to_contain_text("Lap " + str(lap + 1))
        expect(page.locator(".ddu-decision")).not_to_contain_text("Plan changed")
        expect(page.locator(".decision-outcomes")).to_have_count(0)
        chart, frame = samples["later"]
        send()
        expect(track).to_contain_text("Lap " + str(frame["lap"]))
        expect(page.locator(".ddu-decision")).not_to_contain_text("Plan changed")
        page.screenshot(path=dest / "later.png")
        assert not errors and not [c for c in commands if c.get("type") == "confirm"], (errors, commands)
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("replays", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    args.destination.mkdir(parents=True, exist_ok=True)
    data = capture(args.replays)
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=ROOT / "web/dist")
    ) as http:
        Thread(target=http.serve_forever, daemon=True).start()
        try:
            check(f"http://127.0.0.1:{http.server_port}", data, args.destination)
        finally:
            http.shutdown()
    print("Both feeds, automatic DDU, UDP navigation, transient calls and next lap passed.")
