"""Build first with npm --prefix web run build. Render an isolated 800x480 DDU."""

import json
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright


def main(destination=None):
    root = Path(__file__).resolve().parents[1]
    destination = destination or root / "output/tyre-life-ddu"
    destination.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(root))
    from race_life import project

    chart = (
        json.loads(Path(sys.argv[1]).read_text())
        if len(sys.argv) > 1
        else project(
            {"sessionType": 15, "totalLaps": 25, "weather": 0, "gridStart": "M"},
            None,
            {0: {"kgPerLap": 1.44, "tyres": {"M": {"paceMs": 100000, "wearPct": 6.69, "medianAge": 4}}}},
            20000,
        )
    )
    view = {"session": ["1", 1], "phase": "grid", "onGrid": True, "chart": chart}
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=root / "web/dist")
    ) as http:
        Thread(target=http.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome")
                page = browser.new_page(viewport={"width": 800, "height": 480})
                page.route("**/api/ddu/tyre-life", lambda r: r.fulfill(json=view))
                page.route("http://127.0.0.1:8888/**", lambda r: r.abort())
                sockets = []
                def connected(ws):
                    sockets.append(ws)
                    ws.send(json.dumps({"status":"Waiting for timing","frame":None,"udp":{},"wheelKeys":[]}))
                page.route_web_socket("**/ws/live", connected)
                page.goto(f"http://127.0.0.1:{http.server_port}/?display=ddu")
                graph = page.get_by_role(
                    "img", name="Projected tyre life, pit laps and lap time"
                )
                def send_phase(phase, flag, status="Live", session="1/1"):
                    frame = {"session":"1/1","mode":"race","dduStrategyPhase":phase,
                             "isRace":True,"sessionName":"Race","cars":[],"player":-1,
                             "lap":3,"flag":flag,"events":[],"token":"test"}
                    frame["session"]=session
                    sockets[0].send(json.dumps({"status":status,"frame":frame,"udp":{},"wheelKeys":[]}))

                expect(page.get_by_role("region",name="Pit live timing")).to_be_visible()
                page.screenshot(path=destination / "idle-timing.png")
                send_phase("grid", "FORMATION")
                expect(page.locator(".ddu")).to_have_attribute("data-screen", "pit-timing")
                expect(graph).to_have_count(0)
                def udp(*keys):
                    sockets[0].send(json.dumps({"status":"Waiting for timing","frame":None,"udp":{},"wheelKeys":list(keys)}))
                udp("udp/2","udp/2")
                expect(page.get_by_text("Starting fuel",exact=True)).to_be_visible()
                page.screenshot(path=destination / "starting-strategy.png")
                view["chart"] = {**chart, "segments": [], "durationMs": None,
                                 "gridMessage": "Waiting for tyre set inventory from the game"}
                expect(page.get_by_text(view["chart"]["gridMessage"], exact=True)).to_be_visible()
                expect(graph).to_have_count(0)
                expect(page.locator(".life-fuel strong")).to_have_text(f"{chart['fuel']['kg']:.1f} kg")
                raw = {"sessionType":15,"raceKind":"race","totalLaps":25,"weather":0,"length":5000,"player":0,
                       "cars":[{"slot":0,"result":2,"lap":10,"distance":2000,"compound":17,"age":4,
                                "wheelWear":[21,23,23,25],"stints":[(5,16),(255,17)],"fuelKg":25,"fuelMarginLaps":1}]}
                plan = {"mode":"race","acceptedStops":[{"lap":14,"tyre":"H"}]}
                sample = {0:{"kgPerLap":1.44,"tyres":{"M":{"paceMs":100000,"wearPct":5.2,"medianAge":3}}}}
                view.update(phase="race",chart=project(raw,plan,sample,20000))
                send_phase(None,"TRACK CLEAR")
                expect(page.get_by_text("Race strategy",exact=True)).to_be_visible()
                expect(graph.get_by_text("Pit L14",exact=True)).to_be_visible()
                expect(page.get_by_text("L1–5 · Soft",exact=True)).to_be_visible()
                plan["acceptedStops"][0]["lap"] = 12
                view["chart"] = project(raw,plan,sample,20000)
                expect(graph.get_by_text("Pit L12",exact=True)).to_be_visible()
                page.screenshot(path=destination / "live-strategy.png")
                view["chart"].update(
                    locked=True, target=4, comparison={
                        "gainMs": 620, "thresholdMs": 800,
                        "holdRanks": [3,4,4,5,6], "attackRanks": [2,3,3,4,5],
                        "attackStops":[{"lap":13,"tyre":"H"}],
                    }
                )
                detail = page.locator(".life-detail")
                expect(detail).to_contain_text("Est. hold P4 / L13 H P3 · +0.62s · Margin 0.80s")
                page.screenshot(path=destination / "live-comparison.png")
                view["chart"]["comparison"]["expected"] = {
                    "holdRank": 3.0, "attackRank": 2.35, "gain": .65, "gainAfterError": .32,
                    "gainProbability": .75, "sameProbability": .20, "lossProbability": .05,
                }
                for width, height in [(480,272), (800,480)]:
                    page.set_viewport_size({"width":width,"height":height})
                    expect(detail).to_contain_text("Est. avg P3.00 / Alt L13 H P2.35 · +0.65 pos")
                    assert graph.bounding_box()["height"] > 95
                    assert graph.evaluate("""node=>{
                        const box=node.getBoundingClientRect()
                        return [...node.querySelectorAll('text')].every(text=>{
                            const r=text.getBoundingClientRect()
                            return r.left>=box.left-0.5 && r.right<=box.right+0.5
                        })
                    }""")
                    assert detail.evaluate("e=>e.scrollWidth <= e.clientWidth+1")
                    assert detail.bounding_box()["y"] + detail.bounding_box()["height"] <= graph.bounding_box()["y"] + 1
                    page.screenshot(path=destination / f"expected-rank-{width}.png")
                # After commit only the chosen metrics survive for this lap.
                view["chart"].update(comparison=None, change="position_gain", locked=False,
                    risk={"places":1, "holdExpectation":{"rank":3.0}, "expectation":{"rank":2.35}})
                expect(detail).to_contain_text("Est. avg P3.00 → P2.35 · +0.65 pos")
                expect(page.locator(".life-plan")).not_to_contain_text("1 pos. est.")
                page.set_viewport_size({"width":480,"height":272})
                assert detail.evaluate("e=>e.scrollWidth <= e.clientWidth+1")
                page.screenshot(path=destination / "expected-rank-committed.png")
                view["chart"].update(carried=True)
                expect(detail).to_have_count(0)
                view["chart"].update(carried=False, change=None, risk=None)
                expect(page.get_by_text("Last plan · awaiting update",exact=True)).to_have_count(0)
                expect(detail).to_have_count(0)
                view["chart"].update(condition={
                    "target":"RIV", "observed":True, "state":"hold", "kind":"cover", "rivalLap":10,
                    "boxGapMs":320, "waitGapMs":-280, "thresholdMs":800
                })
                expect(detail).to_contain_text("RIV · pit seen · Est. box now 0.32s ahead / wait 1L 0.28s behind · Margin 0.80s")
                expect(page.locator(".life-stats")).to_contain_text("P4")
                for width, height in [(480,272), (800,480)]:
                    page.set_viewport_size({"width":width,"height":height})
                    expect(graph).to_be_visible()
                    assert detail.evaluate("e=>e.scrollWidth <= e.clientWidth+1")
                    assert detail.bounding_box()["y"] + detail.bounding_box()["height"] <= graph.bounding_box()["y"] + 1
                page.screenshot(path=destination / "live-pit-seen.png")
                view["chart"].update(history=[{"start":1,"end":5,"tyre":"S","restartLap":6}])
                expect(page.get_by_text("L1–5 · Soft · Restart L6",exact=True)).to_be_visible()
                page.screenshot(path=destination / "live-after-restart.png")
                view.update(phase="red", onGrid=False, chart={**chart,"onGrid":False})
                send_phase("red", "RED")
                expect(graph).to_be_visible()
                expect(graph.locator("polygon")).to_have_count(len(chart["segments"]))
                expect(graph.locator(".pace-line")).to_have_count(
                    len(chart["segments"])
                )
                for segment in chart["segments"][:-1]:
                    expect(
                        graph.get_by_text(f"Pit L{segment['end']}", exact=True)
                    ).to_be_visible()
                expect(page.get_by_role("button")).to_have_count(0)
                expect(page.get_by_text("Fuel to finish", exact=True)).to_be_visible()
                expect(page.locator(".life-fuel strong")).to_have_text(f"{chart['fuel']['kg']:.1f} kg")
                for width, height in [(1920, 1080), (3500,710), (390, 540), (800, 480)]:
                    page.set_viewport_size({"width": width, "height": height})
                    summary = page.locator(".life-summary").bounding_box()
                    plot = graph.bounding_box()
                    fuel = page.locator(".life-fuel").bounding_box()
                    assert fuel["x"] > 0 and fuel["y"] + fuel["height"] <= height, (width, height, fuel, plot)
                    assert plot["y"] + plot["height"] <= fuel["y"]
                    assert summary["y"] + summary["height"] <= plot["y"]
                    assert abs(summary["x"] - plot["x"]) < 1
                    assert abs(summary["width"] - plot["width"]) < 1
                    page.wait_for_function("""() => {
                        const svg = document.querySelector('.life-chart svg');
                        const axis = svg.querySelector('.life-gridline').getBoundingClientRect();
                        const bounds = svg.getBoundingClientRect();
                        return axis.width >= bounds.width * 0.62
                            && Math.abs(svg.viewBox.baseVal.width * bounds.height / 207 - bounds.width) < 2;
                    }""")
                expect(graph.locator(".life-stint-laps")).to_have_text(
                    [str(s["end"] - int(s["start"])) for s in chart["segments"]]
                )
                page.screenshot(path=destination / "red-flag-stints.png")
                screen = page.locator(".ddu")
                for flag in ("TRACK CLEAR","SC","VSC"):
                    send_phase(None, flag)
                    expect(screen).to_have_attribute("data-screen","pit-timing")
                    page.keyboard.press("[")
                    expect(screen).to_have_attribute("data-screen","info")
                    page.keyboard.press("]")
                    expect(screen).to_have_attribute("data-screen","pit-timing")
                view.update(phase="red",onGrid=False,chart={**chart,"onGrid":False})
                send_phase("red","RED")
                expect(page.get_by_text("Fuel to finish",exact=True)).to_be_visible()
                send_phase("red","TRACK CLEAR")  # Waiting for restart lights.
                expect(screen).to_have_attribute("data-screen","life")
                send_phase(None,"TRACK CLEAR")   # Restart, while HTTP still has the old chart.
                expect(screen).to_have_attribute("data-screen","pit-timing")
                expect(graph).to_have_count(0)
                view.update(source="menu",phase="grid",onGrid=True,chart={**chart,"menuSurface":"Dry"})
                send_phase(None,"TRACK CLEAR","Stale data","last-session/1")
                expect(screen).to_have_attribute("data-screen","pit-timing")
                expect(graph).to_have_count(0)
                browser.close()
        finally:
            http.shutdown()


if __name__ == "__main__":
    main()
