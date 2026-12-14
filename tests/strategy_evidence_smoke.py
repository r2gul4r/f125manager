"""Offline dashboard check with a review from the full 400 ms replay."""

import argparse
import json
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import dt5_smoke
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def sample(replays):
    for name in sorted(replays.glob("[0-9]*-*.json")):
        row = json.loads(name.read_bytes())
        review = row.get("review") or {}
        if not review.get("finish") or review.get("restarts"):
            continue
        for i, change in enumerate(review["changes"]):
            kinds = {e["kind"] for e in change["events"]}
            if (
                {"radio", "mfd", "assessment"} <= kinds
                and any(
                    e["kind"] == "mfd" and e["detail"]["phase"] == "simulated"
                    for e in change["events"]
                )
                and any(e["detail"].get("condition") for e in change["events"])
            ):
                return row, i
    raise AssertionError("No finished race with linked prices, MFD, radio and a rival")


def restart_sample(replays):
    for name in sorted(replays.glob("[0-9]*-*.json")):
        row = json.loads(name.read_bytes())
        report = row.get("review") or {}
        if report.get("restarts") and not report["actual"] and report["changes"]:
            return row
    raise AssertionError("No verified restart without an ordinary pit stop")


def weighted_sample(replays):
    for name in sorted(replays.glob("[0-9]*-*.json")):
        row = json.loads(name.read_bytes())
        report = row.get("review") or {}
        for i, change in enumerate(report.get("changes", [])):
            comp = change.get("comparison") or {}
            if (change.get("reason") == "position_gain" and comp.get("change")
                    and comp.get("expected") and report.get("finish")):
                return row, i, comp["expected"]
    raise AssertionError("No finished race with a weighted rank decision")


def visit_sample(replays, category):
    for name in sorted(replays.glob("[0-9]*-*.json")):
        row = json.loads(name.read_bytes())
        report = row.get("review") or {}
        if (
            report.get("finish")
            and report.get("validation")
            and any(p.get("class") == category for p in report["pits"])
        ):
            return row
    raise AssertionError("Missing pit audit sample: " + category)


def verify(base, replays, dest):
    row, i = sample(replays)
    report = row["review"]
    change = report["changes"][i]
    identity = row["id"]
    restart = restart_sample(replays)
    slow = visit_sample(replays, "long_service")
    wait = visit_sample(replays, "extended_wait")
    weighted, action, score = weighted_sample(replays)
    examples = {r["id"]: r for r in (row, restart, slow, wait, weighted)}
    release = [
        {
            "id": r["id"],
            "track": r["track"],
            "sessionName": "Race",
            "startedMs": int(r["id"].split("-")[0]) // 1000,
            "durationMs": (r["ticks"] - 1) * 400,
            "stops": [],
        }
        for r in examples.values()
    ]
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1920, "height": 1080})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/api/recordings", lambda route: route.fulfill(json=release))
        page.route(
            "**/api/recordings/*/strategy-review",
            lambda route: route.fulfill(
                json=examples[route.request.url.split("/")[-2]]["review"]
            ),
        )
        page.route(
            "**/api/analysis/*",
            lambda route: route.fulfill(json={"laps": [], "samples": []}),
        )
        page.route_web_socket(
            "**/ws/live",
            lambda ws: ws.send(
                json.dumps(
                    {
                        "status": "Waiting for timing",
                        "frame": None,
                        "udp": {},
                        "wheelKeys": [],
                    }
                )
            ),
        )
        page.goto(base + "/")
        page.get_by_role("button", name="Session Analysis").click()
        page.get_by_label("Recorded session").select_option(identity)
        section = page.get_by_role("region", name="Strategy review")
        expect(section).to_contain_text("Recorded P" + str(report["finish"]))
        rows = section.locator("tbody tr")
        expect(rows).to_have_count(len(report["changes"]))
        decision = rows.nth(i)
        expect(decision).to_contain_text(
            "R" + str(change["revision"]) + " · L" + str(change["lap"])
        )
        decision.locator("summary").click()
        detail = decision.locator(".decision-trace")
        for phrase in ("MFD · simulated", "Radio · simulated", "Est. box now"):
            expect(detail).to_contain_text(phrase)
        assert section.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        assert not errors, errors
        section.screenshot(path=dest / "recording-review.png")
        print(identity, "revision", change["revision"], len(change["events"]), "events")
        page.get_by_label("Recorded session").select_option(restart["id"])
        expect(section).to_have_count(1)
        service = restart["review"]["restarts"][0]
        expect(section).to_contain_text(
            f"Red flag · Restart L{service['lap']} · {service['from']} → {service['tyre']}"
        )
        expect(section).to_contain_text("Observed stops · None")
        expect(rows).to_have_count(len(restart["review"]["changes"]))
        assert section.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        assert not errors, errors
        section.screenshot(path=dest / "restart-review.png")
        print(restart["id"], "restart", service)
        page.get_by_label("Recorded session").select_option(identity)
        expect(section).to_have_count(1)
        expect(section).to_contain_text("Recorded P" + str(report["finish"]))
        expect(section).not_to_contain_text("Red flag · Restart")
        for test, category, label in (
            (slow, "long_service", "Long service"),
            (wait, "extended_wait", "Extended wait"),
        ):
            page.get_by_label("Recorded session").select_option(test["id"])
            visit = next(p for p in test["review"]["pits"] if p["class"] == category)
            timing = section.get_by_label("Observed pit timing")
            expect(timing).to_contain_text(label)
            expect(timing).to_contain_text(f"Service {visit['serviceMs'] / 1000:.3f} s")
            if visit["afterMs"] is not None:
                expect(timing).to_contain_text(f"{visit['afterMs'] / 1000:.3f} s")
            checks = section.locator(".validation details")
            expect(checks).to_contain_text("Replay estimates")
            checks.locator("summary").click()
            expect(checks.locator("ol li")).to_have_count(
                len(test["review"]["validation"])
            )
            if any(p["status"] == "other_path" for p in test["review"]["validation"]):
                expect(checks).to_contain_text("simulation only")
            assert section.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
            section.screenshot(path=dest / (category + ".png"))
        page.get_by_label("Recorded session").select_option(weighted["id"])
        expect(rows).to_have_count(len(weighted["review"]["changes"]))
        primary = rows.nth(action).locator("td").nth(2)
        expect(primary).to_contain_text(f"Avg P{score['holdRank']:.2f} → P{score['attackRank']:.2f}")
        expect(primary).to_contain_text(f"+{score['gain']:.2f} pos")
        expect(primary).to_contain_text("Central")
        weighted_trace = rows.nth(action).locator(".decision-trace")
        weighted_trace.locator("summary").click()
        expect(weighted_trace).to_contain_text(f"Est. avg P{score['holdRank']:.2f} → ")
        expect(weighted_trace).to_contain_text(f"P{score['attackRank']:.2f} · +")
        expect(weighted_trace).to_contain_text("Model · Gain")
        expect(weighted_trace).to_contain_text("% · Loss")
        if score["gainAfterError"] is not None:
            expect(weighted_trace).to_contain_text(f"margin · +{score['gainAfterError']:.2f} pos")
        assert section.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        section.screenshot(path=dest / "expected-rank-review.png")
        print(weighted["id"], "modeled gain", score["gain"])
        page.get_by_label("Recorded session").select_option("")
        expect(section).to_have_count(0)
        assert not errors, errors
        browser.close()


def run(replays, destination):
    destination.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=ROOT / "web/dist")
    ) as http:
        Thread(target=http.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{http.server_port}"
            verify(base, replays, destination)
            dt5_smoke.check(base, destination)
        finally:
            http.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("replays", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    run(args.replays, args.destination)
