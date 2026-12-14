"""Render recorded pit timing and an actual accepted plan through the built replay UI."""

import argparse
import csv
import functools
import http.server
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import f125_core
from demo_strategy import Plan
from live_timing import live_frame


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    args = parser.parse_args()
    library = ROOT / "data/recordings"
    with (args.results / "samples.csv").open(encoding="utf-8-sig") as samples:
        held = max(
            (
                r
                for r in csv.DictReader(samples)
                if r["holding"] == "True" and r["attack_ranks"] != "null"
            ),
            key=lambda r: (
                bool(r["threshold_ms"]),
                int(r["upside"]),
                int(r["gain_ms"]),
            ),
        )
    with closing(
        sqlite3.connect(
            (library / "gp-strategy.sqlite3").as_uri() + "?mode=ro", uri=True
        )
    ) as db:
        label, payload, lap = db.execute(
            "SELECT label,plan,lap FROM plan_decisions WHERE rowid=?",
            (held["accepted_decision"],),
        ).fetchone()
    saved = json.loads(payload)
    plan = Plan(
        saved["start"],
        tuple((s["lap"], s["tyre"]) for s in saved["stops"]),
        saved.get("strategyEvidence") or {"acceptedLap": lap},
    )
    with (args.results / "matched-pits.csv").open(encoding="utf-8") as pits:
        wet = max(
            (r for r in csv.DictReader(pits) if r["crossoverPosition"]),
            key=lambda r: int(r["predictedPosition"]) - int(r["crossoverPosition"]),
        )
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler, directory=ROOT / "web/dist"
    )
    with (
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server,
        sync_playwright() as pw,
    ):
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            browser = pw.chromium.launch(channel="chrome")
            for row, clock, selection in [(wet, "originMs", None), (held, "ms", plan)]:
                reader = f125_core.Replay(library / row["recording"])
                frame = live_frame(
                    reader.advance(int(row[clock])), accepted_plan=selection
                )
                frame.update(
                    selectedPlan=label if selection else None,
                    token="replay",
                    wheelKeys=[],
                    plan=selection.wire()
                    if selection
                    else {"start": None, "stops": []},
                )
                data = json.dumps({"status": "Replay", "frame": frame, "udp": None})
                page = browser.new_page(viewport={"width": 1920, "height": 1080})
                page.route_web_socket(
                    "**/ws/replay/*", lambda socket, message=data: socket.send(message)
                )
                page.goto(
                    f"http://127.0.0.1:{server.server_port}/?replay={row['recording']}"
                )
                if selection:
                    panel = page.get_by_label("Accepted and attack comparison")
                    expect(panel).to_contain_text(
                        f"공격안 P{json.loads(row['attack_ranks'])[2]}"
                    )
                    text = (
                        f"변경 기준 {int(row['threshold_ms']) / 1000:.1f}초"
                        if row["threshold_ms"]
                        else "비교할 과거 오차 표본 부족"
                    )
                    expect(panel).to_contain_text(text)
                    expect(page.get_by_text("수락한 전략 유지")).to_be_visible()
                    expect(page.get_by_label("Race strategy call")).to_have_count(0)
                else:
                    panel = page.get_by_role("table", name="After pit")
                    expect(panel).to_contain_text(
                        f"동시 날씨 대응 시 P{row['crossoverPosition']}"
                    )
                    expect(panel).to_contain_text(
                        f"스테이 아웃 시 P{row['predictedPosition']}"
                    )
                print(row["recording"], row[clock], panel.inner_text(), flush=True)
                page.close()
            browser.close()
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
