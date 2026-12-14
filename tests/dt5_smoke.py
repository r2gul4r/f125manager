"""Check the DT5 route against a running Race Engineer server."""

import json
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Plan, timing_snapshot


def check(base: str, output: Path, simhub: str | None = None) -> None:
    output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 800, "height": 480})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        snapshot = dict(timing_snapshot(54, "race"), token="smoke", plan=Plan(stops=()).wire(),
                        wheel={"keys": [], "device": "", "bindings": {}}, totalLaps=27)
        snapshot["forecast"]["recommended"] = "A"
        sockets = []
        commands = []

        def connect(ws):
            sockets.append(ws)
            ws.on_message(lambda payload: commands.append(json.loads(payload)))
            ws.send(json.dumps(snapshot))

        if not simhub:
            page.route("http://127.0.0.1:8888/**", lambda r: r.abort())
        page.route_web_socket("**/ws/demo", connect)
        page.goto(f"{base}/?display=ddu&source=demo")
        def emit(keys, **overrides):
            packet = dict(snapshot, **overrides)
            packet["wheel"] = dict(snapshot["wheel"], keys=keys)
            sockets[0].send(json.dumps(packet))

        expect(page.locator(".ddu")).to_have_attribute("data-screen","f1")
        expect(page.get_by_role("navigation")).to_have_count(0)
        call = page.get_by_role("status", name="Driving pit call")
        expect(call).to_have_count(0)
        first = {"lap": 20, "tyre": "M"}
        watch = page.get_by_role("status", name="Estimated rain")
        wet = {"lap": 16, "tyre": "I"}
        projected = {"automaticStrategy": True, "selectedPlan": "A", "acceptedStops": [wet],
                         "plan": {"start":"M","stops":[wet]}}
        emit([], lap=16, rainWatch={"lap":None, "tyre":"I"}, **projected)
        expect(watch.locator("small")).to_have_text("RAIN WATCH")
        for n in (17, 18):
            emit([], lap=16, rainWatch={"lap":n, "tyre":"I"}, pendingPitReview=True, **projected)
            expect(watch.locator("b")).to_have_text("STAY OUT")
            expect(watch.locator("small")).to_have_text("RAIN EST. L"+str(n))
            expect(call).to_have_count(0)
        assert watch.evaluate("e=>e.scrollWidth<=e.clientWidth+1 && e.getBoundingClientRect().right<=innerWidth")
        watch.screenshot(path=output/"rain-watch.png")
        emit([], lap=16, **projected)
        expect(watch).to_have_count(0)
        expect(call.locator("b")).to_have_text("BOX THIS LAP")
        call.screenshot(path=output/"rain-confirmed.png")
        for phase in ("failed", "deferred"):
            execution = {"phase":phase, "revision":4, "attempts":1}
            emit([], lap=16, planRevision=4, pitExecution=execution, **projected)
            expect(call.locator("b")).to_have_text("BOX THIS LAP")
            expect(call.locator("small")).to_have_text("CHECK MFD")
            assert call.evaluate("e=>e.scrollWidth<=e.clientWidth+1 && e.getBoundingClientRect().right<=innerWidth")
        call.screenshot(path=output/"rain-manual.png")
        emit([], lap=16, planRevision=5, pitExecution=execution, **projected)
        expect(call).not_to_contain_text("CHECK MFD")
        emit([], lap=16, planRevision=4, pitExecution=dict(execution, phase="confirmed"), **projected)
        expect(call).not_to_contain_text("CHECK MFD")
        second = {"lap": 25, "tyre": "H"}
        schedule = {"automaticStrategy": True, "selectedPlan": "A",
                        "plan": {"start":"S", "stops":[first, second]}, "acceptedStops": [first, second]}
        emit([], lap=12, automaticStrategy=True, plan=schedule["plan"])
        expect(call).to_have_count(0)
        for lap, label in [(12,"PIT L20"), (17,"PIT L20 · 3 LAPS"), (18,"PIT L20 · 2 LAPS"),
                           (19,"BOX NEXT LAP"), (20,"BOX THIS LAP")]:
            emit([], lap=lap, **schedule)
            expect(call.locator("b")).to_have_text(label)
            expect(call.get_by_role("img", name="Medium")).to_be_visible()
            expect(call).to_have_attribute("data-box", str(lap == 20).lower())
        emit([], lap=20, planRevision=9, planChangeReason="cover", **schedule)
        expect(call).to_have_attribute("data-revision","9")
        expect(call.locator("small")).to_have_text("COVER")
        emit([], lap=20, planRevision=10, planChangeReason="neutral_pit", flag="VSC", **schedule)
        expect(call.locator("small")).to_have_text("VSC")
        emit([], lap=20, planRevision=11, acceptedStops=[], automaticStrategy=True, holdReason="inside_error")
        expect(call).to_have_count(0)
        emit([], lap=20, planRevision=12, holdReason="awaiting_crossover", **schedule)
        expect(call.locator("small")).to_have_text("GRIP CHECK")
        assert call.evaluate("e=>e.scrollWidth<=e.clientWidth+1 && e.getBoundingClientRect().right<=innerWidth")
        area = call.bounding_box()
        assert area and 68 < area["y"] and area["y"] + area["height"] < 125
        # The accepted plan can change its lap and compound within the same telemetry lap.
        emit([], lap=20, **dict(schedule, acceptedStops=[{"lap":22,"tyre":"I"}]))
        expect(call.locator("b")).to_have_text("PIT L22 · 2 LAPS")
        expect(call.get_by_role("img", name="Intermediate")).to_be_visible()
        in_pit = [dict(c, pit=True) if i == snapshot["player"] else c for i,c in enumerate(snapshot["cars"])]
        live_exit = page.get_by_role("status", name="Estimated pit exit")
        timed = {"rank": 8,"workMs": 1200,"holdMs": None,"released": False,"recovered": False,"tick": 12}
        emit([], lap=20, cars=in_pit, laneForecast=timed, **schedule)
        expect(call).to_have_count(0)
        expect(live_exit).to_have_text("EST. EXIT P8")
        released = dict(timed,rank=12,workMs=2433,holdMs=2125,released=True,tick=70)
        emit([], lap=21, cars=in_pit, laneForecast=released, pendingPitReview=True, **schedule)
        expect(live_exit).to_have_text("EST. EXIT P12")
        assert live_exit.evaluate("e=>e.scrollWidth<=e.clientWidth+1 && e.getBoundingClientRect().right<=innerWidth")
        live_exit.screenshot(path=output/"lane-exit-badge.png")
        for flags in ({"paused":True},{"raceFinished":True},{"flag":"RED"},{"isRace":False}):
            emit([], lap=21,cars=in_pit,laneForecast=released,**flags)
            expect(live_exit).to_have_count(0)
        emit([], lap=21,laneForecast=released,**dict(schedule,acceptedStops=[second]))
        expect(live_exit).to_have_count(0)
        expect(call.locator("b")).to_have_text("PIT L25")
        for flags in ({"pendingPitReview":True}, {"awaitingStint":True}, {"isRace":False},
                      {"cars":in_pit}, {"flag":"RED"}, {"raceFinished":True}):
            emit([], lap=20, **schedule, **flags)
            expect(call).to_have_count(0)
            emit([], lap=20, **schedule)
            expect(call).to_be_visible()
        emit([], lap=20, **dict(schedule, acceptedStops=[second]))
        expect(call.locator("b")).to_have_text("PIT L25")
        expect(call.get_by_role("img", name="Hard")).to_be_visible()
        emit([], lap=24, **dict(schedule, acceptedStops=[]))
        expect(call).to_have_count(0)
        emit(["udp/2"])
        expect(page.get_by_role("status", name="Telemetry status")).to_have_text("Demo")
        expect(page.locator(".plan-choice")).to_have_count(3)
        for title in ("Plan", "Pit schedule", "Pit window", "Est. finish", "Risk"):
            expect(page.get_by_role("columnheader", name=title, exact=True)).to_be_visible()
        expect(page.get_by_label("Plan A preview")).to_contain_text("Stints")
        expect(page.get_by_role("region", name="Selected strategy")).to_have_text("Current planAwaiting plan")
        emit([], lap=16, rainWatch={"lap":18, "tyre":"I"}, pendingPitReview=True, **projected)
        selected = page.get_by_role("region", name="Selected strategy")
        expect(selected).to_contain_text("Stay out · Rain est. L18")
        expect(selected).not_to_contain_text("Pit call locked")
        expect(selected.locator(".rejoin-forecast")).to_have_count(0)
        assert selected.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        selected.screenshot(path=output/"rain-strategy.png")
        assert not commands

        emit([], lap=21,cars=in_pit,laneForecast=released,pendingPitReview=True,**schedule)
        estimate=page.get_by_label("Live pit exit estimate")
        expect(estimate).to_contain_text("P12")
        expect(estimate).to_contain_text("2.43s")
        expect(estimate).to_contain_text("2.13s")
        assert estimate.evaluate("e=>e.scrollWidth<=e.clientWidth+1 && e.getBoundingClientRect().right<=innerWidth")
        page.screenshot(path=output/"lane-exit-strategy.png")
        emit([],lap=21,cars=in_pit,laneForecast=timed,**schedule)
        expect(estimate).to_contain_text("Service so far")
        expect(estimate).to_contain_text("—")
        emit([])
        expect(estimate).to_have_count(0)
        assert not commands

        emit(["udp/6", "udp/9"])
        expect(page.get_by_label("Plan B preview")).to_be_visible()
        assert len(commands) == 1 and commands[0]["planId"] == "B"
        selected = {"selectedPlan": "B", "plan": {"start": "M", "stops": commands[0]["stops"]},
                        "notice": "대시보드 전략 적용됨"}
        footer = page.locator(".ddu-footer")
        emit([], **selected, gameSync="게임 MFD 미확인 · 목표 M · 게임 창 확인 필요")
        expect(footer).to_contain_text("전략 적용 · MFD 미확인 M")
        emit([], **selected, gameSync="게임 MFD 확인 · 다음 타이어 M")
        expect(footer).to_contain_text("전략 적용 · MFD 확인 M")
        expect(page.locator(".race-strategy .race-note")).to_have_count(0)
        expect(page.get_by_role("region", name="Selected strategy")).to_contain_text("Plan B")
        expect(page.get_by_role("button", name="Request Codex plan")).to_have_count(0)
        current = page.get_by_label("Selected strategy")
        goal = current.get_by_label("Projected finish target")
        expect(goal).to_contain_text("P8")
        emit([], **selected, automaticStrategy=True, acceptedFinishPosition=3)
        expect(goal).to_contain_text("P3")
        emit([], **selected, automaticStrategy=True)
        expect(goal).to_contain_text("—")
        emit([], **selected)
        expect(goal).to_contain_text("P8")
        footer_box = footer.bounding_box()
        assert footer_box["height"] <= 20 and footer_box["y"] + footer_box["height"] == 480
        assert current.bounding_box()["y"] < page.locator(".plan-table").bounding_box()["y"]
        assert current.locator(".recommended-stops").evaluate("e=>parseFloat(getComputedStyle(e).fontSize)") >= 32
        assert page.locator(".rejoin-neighbours > span").evaluate_all("""cells =>
            cells.length === 2 && cells.every(cell => {
                const range = document.createRange();
                range.selectNodeContents(cell);
                const bounds = cell.getBoundingClientRect(), text = range.getBoundingClientRect();
                return text.left >= bounds.left - 1 && text.right <= bounds.right + 1;
            })""")
        page.screenshot(path=output / "dt5-plan-selection.png")
        assert page.locator(".ddu").evaluate("el=>el.scrollWidth===innerWidth && el.scrollHeight===innerHeight")

        # Old recordings may contain an advisor payload. It must not affect the active plan.
        busy = dict(selected, plan={"start":"M","stops":[{"lap":22,"tyre":"I"},{"lap":25,"tyre":"S"}]},
                    observedStints=[{"lap":12,"tyre":"M"}],
                    advisor={"available":True,"plan":{"start":"M","stops":[{"lap":25,"tyre":"S"}]}})
        emit(["udp/3"], **busy)
        expect(current).to_contain_text("L22")
        expect(page.get_by_role("button",name="Apply Codex plan")).to_have_count(0)
        assert len(commands) == 1
        page.wait_for_function("""() => {
            const sheet = document.querySelector('.ddu-strategy-sheet').getBoundingClientRect();
            return sheet.bottom <= document.querySelector('.ddu-footer').getBoundingClientRect().top + 1;
        }""")
        assert page.locator(".race-strategy").evaluate("el=>el.scrollHeight===el.clientHeight")
        for button in page.locator(".plan-choice").all():
            box = button.bounding_box()
            assert box and 0 <= box["y"] and box["y"] + box["height"] <= footer_box["y"]

        emit([], **busy, automaticStrategy=True, awaitingStint=True)
        expect(current).to_contain_text("Waiting for tyre history")
        expect(current).not_to_contain_text("L22")
        emit([], **busy, automaticStrategy=True, acceptedStops=[], pendingPitReview=True)
        expect(current).to_contain_text("Checking pit strategy")
        expect(goal).to_have_count(0)
        expect(current).not_to_contain_text("Stay out")
        emit([], **busy, automaticStrategy=True, acceptedStops=[])
        expect(current).to_contain_text("Stay out")
        expect(current).not_to_contain_text("L22")
        emit(["udp/2"])
        expect(page.locator(".ddu")).to_have_attribute("data-screen","life")
        emit(["udp/2"])
        info = page.get_by_label("My Race info")
        expect(info.get_by_text("Nearby Drivers",exact=True)).to_be_visible()
        for label in ("Position","Ahead","Behind","Current Tyre","Pace"):
            expect(info.get_by_role("heading",name=label).first).to_be_visible()
        expect(info.locator(".neighbors tr.me")).to_have_count(1)
        expect(info.locator(".pace-line strong")).to_have_text(["Awaiting pace data"] * 2)
        expect(info.locator(".pace-line small")).to_have_text(["SC · Waiting for green"] * 2)
        tyre = info.locator(":scope > .tyre-summary:last-child")
        expect(tyre).to_be_visible()
        tyre_box = tyre.bounding_box()
        pace_box = info.locator(".pace").bounding_box()
        nearby_box = info.locator(".neighbors table").bounding_box()
        assert tyre_box["x"] == pace_box["x"] and tyre_box["y"] >= pace_box["y"] + pace_box["height"]
        tyre_bottom = tyre_box["y"] + tyre_box["height"]
        assert abs(tyre_bottom - (nearby_box["y"] + nearby_box["height"])) <= 2
        assert footer_box["y"] - 12 <= tyre_bottom <= footer_box["y"]
        assert page.locator(".ddu-info").evaluate("el=>el.scrollHeight===el.clientHeight && el.scrollWidth===el.clientWidth")
        page.screenshot(path=output/"dt5-race-info.png")
        emit(["udp/9","udp/2"])
        expect(page.locator(".ddu")).to_have_attribute("data-screen","f1")
        emit(["udp/1","udp/1","udp/1"])
        expect(page.locator(".plan-choice")).to_have_count(3)
        assert len(commands) == 1

        quali_cars = [dict(car, bestMs=90000+car["position"]*100, gapMs=(car["position"]-1)*100)
                      for car in snapshot["cars"]]
        quali_cars[-1].update(bestMs=0, gapMs=None)
        me = quali_cars[snapshot["player"]]
        me.update(pit=True, speed=0, tyre="M", bestMs=90123)
        quali = {"isRace": False, "sessionName": "Q1", "trackId": 2, "timeLeft": 65, "cars": quali_cars}
        emit([], **quali)
        board = page.get_by_role("region", name="Pit live timing")
        display = board
        standings = display.get_by_role("table", name="Driver standings")
        expect(standings.locator("tbody tr")).to_have_count(len(quali_cars))
        expect(standings.get_by_role("columnheader")).to_have_text([
            "Driver","Best lap","Int","Gap","S1","S2","S3","Tyre","km/h"])
        expect(display.get_by_label("Session time remaining")).to_have_text("1:05")
        expect(standings.locator("tr.player")).to_contain_text(quali_cars[snapshot["player"]]["code"])
        expect(standings.locator("tbody tr").nth(1)).to_contain_text("+0.100")
        expect(standings.locator("tbody tr").last.locator("td").first).to_have_text("—")
        expect(page.locator(".ddu-external")).to_be_hidden()
        expect(display.get_by_role("navigation")).to_have_count(0)
        circuit = display.locator(".circuit")
        viewbox = [float(n) for n in circuit.get_by_role("img").get_attribute("viewBox").split()]
        assert 0 < viewbox[2] < 1252 and 0 < viewbox[3] <= 704, viewbox
        expect(circuit.locator("image.circuit-art")).to_have_attribute("href","/circuits/timing/shanghai.webp")
        expect(circuit.locator("[data-marker][data-selected=true]")).to_have_attribute("data-marker",quali_cars[snapshot["player"]]["code"])
        expect(board.locator(".event-log,.tyre-history")).to_have_count(0)
        expect(standings.locator(".player .tyre-badge")).to_have_count(1)
        expect(standings.locator(".player .tyre-badge")).to_have_attribute("data-compound","M")
        personal = board.get_by_role("region", name="My session result")
        expect(personal).to_contain_text(f"P{me['position']}")
        expect(personal).to_contain_text("1:30.123")
        for selector in (".quali-standings tbody tr:last-child",".sectors",".quali-personal"):
            box = board.locator(selector).bounding_box()
            assert box["y"] >= 0 and box["y"]+box["height"] <= 480
        assert circuit.bounding_box()["width"] > 320
        page.screenshot(path=output/"dt5-pit-timing.png")
        overflow = standings.evaluate("""el=>[...el.querySelectorAll('th,td')].filter(c=>c.scrollWidth>c.clientWidth+1)
            .map(c=>[c.textContent,c.clientWidth,c.scrollWidth])""")
        assert not overflow, overflow
        me.update(pit=False)
        emit([], **quali)
        expect(page.locator(".ddu-external")).to_be_visible()
        expect(board).to_have_count(0)
        me.update(pit=True, bestMs=0)
        emit([], **dict(quali, player=-1))
        expect(board).to_be_visible()
        emit([], **quali)
        expect(personal.locator("strong").last).to_have_text("—")
        emit(["udp/2"], **quali)
        expect(page.locator(".ddu")).to_have_attribute("data-screen","strategy")
        emit(["udp/1"], **quali)
        expect(board).to_be_visible()
        for name in ("FP1","FP2","FP3","Practice","Q2","Q3","One-shot qualifying","SQ1","SQ2","SQ3","Sprint qualifying","Qualifying"):
            emit([], **dict(quali, sessionName=name))
            expect(display.locator(".quali-session > b")).to_have_text(name)
        for speed in (60, 1, None, 0):
            me.update(speed=speed)
            emit([], **dict(quali, sessionName="FP1"))
            expect(page.locator(".ddu")).to_have_attribute("data-screen","pit-timing" if speed==0 else "f1")
        emit([], **dict(quali, sessionName="Race", isRace=True))
        expect(page.locator(".ddu-external")).to_be_visible()
        expect(board).to_have_count(0)
        assert len(commands) == 1

        page.set_viewport_size({"width":1920, "height":1080})
        page.goto(f"{base}/?source=demo")
        page.get_by_role("button", name="My Race",exact=True).click()
        sockets[-1].send(json.dumps(dict(snapshot, **selected)))
        active_plan = page.get_by_label("Selected strategy")
        expect(active_plan).to_contain_text("Plan B")
        page.locator(".plan-choice").first.hover()
        expect(page.get_by_label("Plan A preview")).to_be_visible()
        expect(active_plan).to_contain_text("Plan B")
        assert active_plan.bounding_box()["y"] < page.locator(".plan-table").bounding_box()["y"]
        assert active_plan.locator(".recommended-stops").evaluate("e=>parseFloat(getComputedStyle(e).fontSize)") >= 32
        expect(page.get_by_text("Request Codex plan",exact=True)).to_have_count(0)
        title_box = active_plan.locator(".recommended-stops > b").bounding_box()
        next_box = active_plan.locator(".next-compound").bounding_box()
        exit_box = active_plan.locator(".rejoin-forecast").bounding_box()
        assert abs(title_box["y"] - next_box["y"]) < 3 and exit_box["y"] >= next_box["y"] + next_box["height"] - 1
        page.screenshot(path=output/"desktop-current-plan.png")
        page.goto(f"{base}/desktop.html?display=timing&source=demo")
        timing = page.frame_locator("iframe")
        expect(timing.locator(".tower tbody tr")).to_have_count(24)
        expect(timing.get_by_role("navigation").get_by_role("button")).to_have_count(2)
        timing.get_by_role("button", name="Session Analysis").click()
        packet = dict(snapshot, wheel=dict(snapshot["wheel"], keys=[f"udp/{i}" for i in range(1,10)]))
        sockets[-1].send(json.dumps(packet))
        expect(timing.get_by_role("main", name="Session Analysis")).to_be_visible()
        expect(timing.get_by_role("button", name="My Race")).to_have_count(0)
        timing.get_by_role("button", name="Live Timing").click()
        expect(timing.locator(".tower tbody tr")).to_have_count(24)
        assert len(commands) == 1
        page.set_viewport_size({"width":800, "height":480})
        if simhub:
            health = f"{base}/api/health"
            page.route(health, lambda route: route.abort())
            page.goto(f"{simhub}/f125-ddu.html")
            expect(page.get_by_role("status")).to_have_text("Race Engineer 앱 대기 중")
            page.unroute(health)
            ddu = page.frame_locator("iframe")
            expect(ddu.locator(".ddu")).to_be_visible(timeout=10000)
            content=ddu.frame_locator("iframe.ddu-external")
            expect(ddu.locator("iframe.ddu-external")).to_have_attribute("title","PFM21 F1 26")
            if ddu.get_by_label("Pit live timing").is_visible():
                expect(ddu.locator(".quali-standings tbody tr").first).to_be_visible()
            else:
                expect(content.locator('[data-name="dashboard"]').first).to_be_visible(timeout=30000)
                page.screenshot(path=output/"dt5-formula.png")
            print("SimHub dashboard rendered at 800x480")
        assert not errors, errors
        print("800x480 strategy, confirmed plan, dedicated live timing and live socket passed")
        browser.close()


if __name__ == "__main__":
    check(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765",
          Path("output/dt5"), sys.argv[2] if len(sys.argv) > 2 else None)
