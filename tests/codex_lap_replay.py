"""Recorded UDP, Rust plan selection and replay display checks in Chromium."""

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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
import server
from live_timing import live_frame
from wheel_input import WheelInput

RECORDING = "1794738164870921-629b389d612e65cc"
def check_retained_preview(browser, url, frame):
    # Reproduce the screenshot with a past, unserved L7 soft in the committed plan.
    hard = {"lap":12, "tyre":"H"}
    previous = {**frame["forecast"], "lap":9}
    snapshot = {**frame, "plan":{"start":"M", "stops":[{"lap":7,"tyre":"S"},hard]},
                "forecast":None, "previousPlans":previous}
    page = browser.new_page()
    sockets = []

    def connect(ws):
        sockets.append(ws)
        ws.send(json.dumps(snapshot))

    page.route_web_socket("**/ws/demo", connect)
    page.goto(url+"?source=demo")
    page.get_by_role("button", name="My Race", exact=True).click()
    row = page.get_by_role("row").filter(has=page.get_by_role("button",name="Plan A · Balanced"))
    bar = page.get_by_label("Plan A preview").locator(".stint-bar")
    expect(row.locator(".stop-sequence")).to_contain_text("1 stop")
    expect(bar.locator("small")).to_have_text(["9–11","12–27"])
    assert [b.get_attribute("data-compound") for b in bar.locator("> span").all()] == ["M","H"]
    # Replace the retained forecast while the same accordion stays open.
    updated = {**previous["plans"][0], "stops":[{"lap":10,"tyre":"S"},hard]}
    forecast = {**previous, "plans":[updated,*previous["plans"][1:]]}
    sockets[-1].send(json.dumps({**snapshot,"forecast":forecast,"previousPlans":None}))
    expect(row.locator(".stop-sequence")).to_contain_text("2 stops")
    expect(bar.locator("small")).to_have_text(["9–9","10–11","12–27"])
    page.close()


def check(root, output):
    with TemporaryDirectory() as scratch, socket.socket() as listener:
        env = {
            "F125_UDP_PORT": "0",
            "F125_RECORDING_DIR": scratch,
            "F125_PRACTICE_SAVE_DIR": str(Path(scratch) / "absent"),
            "LOCALAPPDATA": scratch,
        }
        listener.bind(("127.0.0.1", 0))
        application = uvicorn.Server(uvicorn.Config(server.app, log_level="warning"))
        with (
            patch.dict(os.environ, env),
            patch.object(WheelInput, "add", lambda *args: None),
        ):
            worker = threading.Thread(
                target=lambda: asyncio.run(application.serve(sockets=[listener]))
            )
            worker.start()
            try:
                deadline = monotonic() + 15
                while not application.started and monotonic() < deadline:
                    sleep(0.05)
                assert application.started
                server.app.state.record_dir = root
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(channel="chrome", headless=True)
                    page = browser.new_page(viewport={"width": 1920, "height": 1080})
                    messages, errors, sent = [], [], []
                    page.on("websocket", lambda ws: ws.on("framesent", lambda data: sent.append(json.loads(data))))
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.on(
                        "websocket",
                        lambda ws: ws.on(
                            "framereceived",
                            lambda payload: messages.append(json.loads(payload)),
                        ),
                    )
                    page.goto(
                        f"http://127.0.0.1:{listener.getsockname()[1]}/?replay={RECORDING}"
                    )
                    slider = page.get_by_label("Replay time")
                    expect(slider).to_be_visible()
                    page.get_by_role("button", name="My Race", exact=True).click()

                    def seek(ms):
                        page.wait_for_function(
                            """ms => Number(document.querySelector('[aria-label="Replay time"]')?.max) >= ms""",
                            arg=ms,
                        )
                        slider.evaluate(
                            """(el,ms)=>{
                            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(el,String(ms));
                            el.dispatchEvent(new Event('input',{bubbles:true}));
                        }""",
                            ms,
                        )
                        try:
                            expect(slider).to_have_value(str(ms), timeout=15000)
                        except AssertionError:
                            print("Replay status:", messages[-1].get("error"), page.locator("body").inner_text()[:350], errors, flush=True)
                            raise
                        for _ in range(100):
                            if (
                                messages
                                and messages[-1].get("playback", {}).get("ms") == ms
                            ):
                                return messages[-1]["frame"]
                            page.wait_for_timeout(50)
                        raise AssertionError(
                            "Replay clock did not reach requested sample"
                        )

                    for ms, reason in [(122000, "Waiting for timing gaps"), (1351000, "Waiting for tyre history")]:
                        pending = seek(ms)
                        assert not pending["forecast"] and not pending.get("previousPlans")
                        expect(page.locator(".plan-comparison h3")).to_contain_text(reason)
                    # Seeking directly into a gap outage must still give a read-only preview.
                    for ms in (796000, 728000, 747000):
                        frame = seek(ms)
                        assert not frame["forecast"] and frame["previousPlans"]["lap"] == frame["lap"]
                        expect(page.locator(".plan-comparison h3")).to_contain_text("Last forecast")
                        for key in "ABC":
                            choice = page.get_by_role("button", name=f"Plan {key} ·", exact=False)
                            choice.hover()
                            preview = page.get_by_label(f"Plan {key} preview")
                            stop = frame["previousPlans"]["plans"]["ABC".index(key)]["stops"][0]
                            offset = stop["lap"] - frame["previousPlans"]["lap"]
                            outlook = frame["previousPlans"]["tyreExits"][offset]
                            after = preview.get_by_role("table", name="After pit")
                            expect(after.locator("tbody td").nth(1)).to_have_text(f"P{outlook['position']}")
                            expect(after.locator(".rank-driver b")).to_have_text(
                                [code for code in (outlook["before"], outlook["after"]) if code])
                            service = preview.get_by_role("table", name="Pit service comparison")
                            for idx, (rank, loss, _) in enumerate(frame["previousPlans"]["serviceRejoins"][offset]):
                                expect(service.locator("tbody tr").nth(idx).locator("td")).to_have_text(
                                    [f"{loss/1000:.2f}s", f"P{rank}"])
                            expect(preview.locator(".cut-outcome strong")).to_have_text(
                                [re.compile(r"^\d+%$"), re.compile(r"^\d+%$")])
                            choice.click()
                            expect(page.get_by_label("Selected strategy")).not_to_contain_text(f"Plan {key}")
                            percent = preview.locator(".cut-outcome").first
                            badge = percent.locator(".rank-driver").first.bounding_box()
                            value = percent.locator("strong").bounding_box()
                            assert value["y"] >= badge["y"] + badge["height"] - 1
                    old = seek(1076000)
                    new = seek(1085000)
                    assert old["session"] != new["session"]
                    assert {e["id"] for e in old["events"]} <= {e["id"] for e in new["events"]}
                    assert any(e["label"] == "플래시백" for e in new["events"])
                    lap12 = seek(1093000)
                    assert lap12["session"] == new["session"] and lap12["lap"] == 12
                    plans = lap12["forecast"]["plans"]
                    assert [p["id"] for p in plans] == list("ABC")
                    assert [p["stop"] for p in plans] == [
                        {"lap": n, "tyre": "H"} for n in (12, 12, 13)
                    ]
                    for key in "ABC":
                        choice = page.get_by_role("button", name=f"Plan {key} ·", exact=False)
                        expect(choice).to_be_enabled()
                        choice.hover()
                        table = page.get_by_label(f"Plan {key} preview").get_by_role("table", name="After pit")
                        expect(table.locator("tbody td").nth(1)).to_have_text("P1")
                    page.get_by_role("button", name="Plan A ·", exact=False).hover()
                    page.locator(".race-strategy").screenshot(path=str(output/"monza-1813-plans.png"))
                    page.get_by_role("button", name="Live Timing", exact=True).click()
                    event_frame = page.locator(".event-id .name-frame").first
                    expect(event_frame).to_have_css("border-top-width", "0px")
                    assert event_frame.evaluate("(e)=>getComputedStyle(e).paddingTop===getComputedStyle(e).paddingRight")
                    page.get_by_role("button", name="My Race", exact=True).click()
                    print("PASS Monza 12:08 / 13:16 A/B/C previews and flashback event history", flush=True)
                    for ms, key, expected in [
                        (1137000, "A", ["20.37s", "P1", "25.57s", "P2"]),
                        (2396000, "B", ["20.35s", "P2", "25.55s", "P2"]),
                        (1152000, "A", ["20.37s", "P1", "25.57s", "P2"]),
                    ]:
                        sample = seek(ms)
                        choice = page.get_by_role("button", name=f"Plan {key} ·", exact=False)
                        choice.hover()
                        preview = page.get_by_label(f"Plan {key} preview")
                        service = preview.get_by_role("table", name="Pit service comparison")
                        expect(service.locator("tbody td")).to_have_text(expected)
                        if ms == 1152000:
                            assert sample["lap"] == 13 and sample["forecast"] is None
                            assert [p["id"] for p in sample["previousPlans"]["plans"]] == list("ABC")
                            expect(page.locator(".plan-comparison h3")).to_contain_text("Before pit entry")
                            expect(service.locator("caption")).to_contain_text("L12")
                            choice.click()
                            expect(page.get_by_label("Selected strategy")).not_to_contain_text("Plan A")
                    exited = seek(1166042)
                    assert exited["forecast"]["plans"][0]["stops"] == [] and not exited.get("previousPlans")
                    assert exited["cars"][exited["player"]]["tyre"] == "H"
                    print("PASS Monza pit service at 18:57 / 39:56 and read-only pit plans at 19:12", flush=True)
                    # Drag backward through many input events while frames arrive.
                    # A single release must restore the final cursor and recorded lap.
                    for playing in (False, True):
                        seek(2400000)
                        if playing:
                            page.get_by_role("button", name="Play",exact=True).click()
                            expect(page.get_by_label("Playback speed")).to_have_value("1")
                        bounds = slider.bounding_box()
                        x,y,w = bounds["x"],bounds["y"]+bounds["height"]/2,bounds["width"]
                        first_message = len(sent)
                        page.mouse.move(x+w*.94,y)
                        page.mouse.down()
                        page.mouse.move(x+w*.35,y,steps=18)
                        dest = int(slider.input_value())
                        page.wait_for_timeout(250)
                        expect(slider).to_have_value(str(dest))
                        assert not any("ms" in cmd for cmd in sent[first_message:])
                        page.mouse.up()
                        for _ in range(200):
                            if messages[-1].get("playback",{}).get("ms")==dest:
                                break
                            page.wait_for_timeout(25)
                        assert messages[-1]["playback"]["ms"] == dest
                        assert [p["ms"] for p in sent[first_message:] if "ms" in p] == [dest]
                        expect(page.get_by_label("Playback speed")).to_have_value("0")
                        assert 820000 < dest < 920000
                        reference = f125_core.Replay(root / RECORDING)
                        expected = live_frame(reference.advance(dest), pit_ms=reference.pit_loss_ms)
                        restored = messages[-1]["frame"]
                        assert restored["lap"] == expected["lap"]
                        assert restored["pitComparisons"] == json.loads(json.dumps(expected["pitComparisons"]))
                        expect(page.locator(".race-caption")).to_contain_text(f"Current lap L{expected['lap']}")
                        expect(slider).to_have_value(str(dest))
                    print("PASS Monza backward pointer drag, playing and paused",flush=True)
                    rows = page.locator(".plan-table tr:has(.plan-choice)")
                    seek(661000)
                    rows.first.get_by_role("button").focus()
                    risk = page.get_by_label("Plan A preview").get_by_role("table", name="Risk details")
                    expect(risk.get_by_role("columnheader")).to_have_text(["Pit entry → exit","Traffic ahead ≤3s","Undercut by","Overcut by"])
                    cells = risk.get_by_role("cell")
                    expect(cells.nth(0)).to_have_text("P2 → P12 10 lost")
                    expect(cells.nth(1).locator(".name-frame b")).to_have_text(["HAD"])
                    expect(cells.nth(1).locator(".traffic-car strong")).to_have_text(["+0.385s"])
                    for cell in (cells.nth(2),cells.nth(3)):
                        expect(cell.locator(".name-frame b")).to_have_text(["COR","PIA"])
                        expect(cell.locator("strong")).to_have_text("0%")
                        expect(cell).not_to_contain_text("0/5")
                    risk.screenshot(path=str(output/"monza-risk-1101.png"))
                    rows.nth(1).get_by_role("button").focus()
                    risk_b = page.get_by_label("Plan B preview").get_by_role("table", name="Risk details")
                    traffic = risk_b.get_by_role("cell").nth(1)
                    expect(traffic.locator(".traffic-car:visible .name-frame b")).to_have_text(["PER","ALO"])
                    more = traffic.get_by_role("button")
                    expect(more).to_have_text("+4")
                    first, second = [car.bounding_box() for car in traffic.locator(".traffic-car").all()]
                    toggle = more.bounding_box()
                    assert first["y"] + first["height"] <= second["y"] and abs(first["x"]-second["x"]) < 1
                    assert toggle["x"] >= second["x"] + second["width"]
                    assert abs(toggle["y"]+toggle["height"]/2-second["y"]-second["height"]/2) < 1
                    risk_b.screenshot(path=str(output/"monza-risk-1101-B.png"))
                    more.click()
                    expect(traffic.locator(".traffic-car:visible .name-frame b")).to_have_text(["PER","ALO","BOR","VER","STR","OCO"])
                    expect(traffic.locator(".traffic-car:visible strong")).to_have_text(["+0.279s","+0.695s","+1.878s","+2.295s","+2.562s","+2.829s"])
                    more.click()
                    seek(850400)
                    seek(850500)
                    expected_exits = {
                        "A": ("P3",["ALB","HAD"],["+4.947s","−4.073s"],["closing","opening"]),
                        "B": ("P4",["HAD","LIN"],["+0.340s","−1.193s"],["closing","opening"]),
                        "C": ("P3",["ALB","HAD"],["+4.381s","−4.928s"],["closing","opening"]),
                    }
                    for key in "ABCA":
                        button = rows.nth("ABC".index(key)).get_by_role("button")
                        button.hover()
                        panel = page.get_by_label(f"Plan {key} preview")
                        table = panel.get_by_role("table",name="After pit")
                        rank, drivers, gaps, trends = expected_exits[key]
                        expect(table.locator("tbody td").nth(1)).to_have_text(rank)
                        expect(table.locator(".rank-driver b")).to_have_text(drivers)
                        selected_gaps = page.get_by_label("Selected strategy").locator(".exit-neighbour strong")
                        numbers = table.locator(".exit-neighbour strong")
                        expect(numbers).to_have_text(gaps)
                        for number, trend in zip(numbers.all(),trends):
                            expect(number).to_have_attribute("data-trend",trend)
                            if trend!="steady":
                                color = {"opening":"rgb(255, 218, 89)","closing":"rgb(113, 223, 139)"}[trend]
                                expect(number).to_have_css("color",color)
                        metrics = panel.get_by_role("table", name="Risk details").get_by_role("cell")
                        expect(metrics.nth(2).locator("strong")).to_have_text("0%")
                        expect(metrics.nth(3).locator("strong")).to_have_text("0%")
                        for pair in page.locator(".exit-neighbour").all():
                            badge = pair.locator(".rank-driver").bounding_box()
                            gap = pair.locator("strong").bounding_box()
                            assert badge["x"]+badge["width"] <= gap["x"]
                            assert abs(badge["y"]+badge["height"]/2-gap["y"]-gap["height"]/2) < 1
                        for row in [page.locator(".plan-table > thead > tr"), *rows.all()]:
                            for col in row.locator(":scope > :is(th,td):not(:first-child)").all():
                                expect(col).to_have_css("text-align","center")
                        risk_table = panel.get_by_role("table", name="Risk details")
                        for cells in (risk_table.get_by_role("columnheader"),metrics):
                            expect(cells).to_have_count(4)
                            for n, cell in enumerate(cells.all()):
                                expect(cell).to_have_css("text-align","center")
                                if n: expect(cell).to_have_css("border-inline-start-width","1px")
                        panel.screenshot(path=str(output/f"monza-after-pit-{key}.png"))
                        if key=="B":
                            page.screenshot(path=str(output/"monza-A-hover-B.png"))
                        button.click()
                        expect(page.get_by_label("Selected strategy")).to_contain_text("Plan "+key)
                        expect(table).to_be_visible()
                        expect(page.get_by_text("재생 계획 적용됨",exact=True)).to_have_count(0)
                        expect(table.locator("tbody td").nth(1)).to_have_text(rank)
                        expect(selected_gaps).to_have_text(gaps)
                        if key=="A":
                            page.screenshot(path=str(output/"monza-A-selected.png"))
                    seek(302000)
                    for key, under in (("B","0%"),("C","60%"),("A","0%")):
                        rows.nth("ABC".index(key)).get_by_role("button").focus()
                        metrics = page.get_by_label(f"Plan {key} preview").get_by_role("table", name="Risk details").get_by_role("cell")
                        expect(metrics.nth(2).locator("strong")).to_have_text(under)
                        expect(metrics.nth(3).locator("strong")).to_have_text("0%")
                    print("PASS Monza L9 A/B/C/A ranks, gap colours, losses; L3 undercut 0/60/0%",flush=True)
                    frame = seek(566000)
                    assert frame["lap"] == 6
                    rows = page.locator(".plan-table tr:has(.plan-choice)")
                    labels = rows.locator(".stop-sequence")
                    expect(labels).to_have_count(3)
                    schedules = labels.all_text_contents()
                    wire = {p["id"]:p["stops"] for p in frame["forecast"]["plans"]}
                    assert len(wire["A"])==1 and len(wire["B"])==2, wire
                    for key in "ABCA":
                        rows.nth("ABC".index(key)).get_by_role("button").click()
                        expect(page.get_by_label("Selected strategy")).to_contain_text("Plan "+key)
                        assert labels.all_text_contents()==schedules, (key,schedules,labels.all_text_contents())
                        current = messages[-1]["frame"]
                        assert current["plan"]["stops"]==wire[key]
                        assert {p["id"]:p["stops"] for p in current["forecast"]["plans"]}==wire
                    page.screenshot(path=str(output/"monza-my-race-full-hd.png"))
                    print("PASS Monza 09:26 paused A/B/C/A:", schedules)
                    expect(page.get_by_role("button", name="Request Codex plan")).to_have_count(0)
                    assert not errors, errors
                    browser.close()
            finally:
                application.should_exit = True
                worker.join(10)
                assert not worker.is_alive()


if __name__ == "__main__":
    folder = Path("output/playwright")
    folder.mkdir(parents=True, exist_ok=True)
    check(Path(sys.argv[1]).resolve(), folder)
