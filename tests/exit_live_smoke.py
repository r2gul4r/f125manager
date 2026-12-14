"""Replay scored visits through the real live observer and websocket handler.

Use a fresh temporary DB, no network listener, radio, keyboard or game process.
Trial data supplies probe times and *assertions* only, never an input to a price.
"""

import argparse
import asyncio
import csv
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import exit_scores
import rejoin_scores
import strategy_replay as runner

import f125_core
import server
import strategy_validation
from practice_sim import player
from race_strategy import AdvisorView, RacePlanStore


class Checks:
    def __init__(self, source, store, stream, row):
        self.headers = {}
        self.stream = stream
        self.store = store
        self.source = source
        self.row = row
        self.view = AdvisorView(store, directions=True)
        self.entry, self.exit = int(row["entryMs"]), int(row["exitMs"])
        self.tick = int(row["forecastTick"])
        self.times = iter(
            range(max(0, self.entry // 400 * 400 - 6000), self.exit + 2400, 400)
        )
        self.before = self.seen = self.after = self.had_stale = False
        self.frames = 0
        self.raw = None
        self.recovery = "previous" not in row
        self.manifest = json.loads((source / "manifest.json").read_bytes())
        self.start = self.manifest["startedMs"]

    async def accept(self):
        self.advance()

    def advance(self):
        for t in self.times:
            raw = self.stream.advance(t)
            if raw.get("paused") or not player(raw):
                continue
            raw.update(
                recordingId=self.source.name,
                recordingStartMs=self.start,
                timingMs=t,
                ageMs=0,
            )
            if not self.view.weekend:
                runner.seed(self.view, raw, self.start, self.stream.pit_loss_ms)
            frame = self.view.render(raw, pit_ms=self.stream.pit_loss_ms)
            if not frame:
                continue
            # Receiver timing is relative to this recording. The writer uses
            # a UTC timestamp. Simulate 1 ms between sampling and publication.
            with patch(
                "rejoin_shadow.time_ns", return_value=(self.start + t + 1) * 1_000_000
            ):
                self.store.trace.observe(frame, raw=raw)
            server.app.state.radio_snapshot = (
                server.radio_context(raw),
                monotonic(),
                frame,
            )
            self.raw, self.t = raw, t
            return
        raise server.WebSocketDisconnect()

    async def send_json(self, payload):
        data = json.loads(json.dumps(payload, allow_nan=False))
        frame = data["frame"]
        estimate = frame.get("laneForecast")
        me = player(self.raw)
        if self.raw["ageMs"] > 2000:
            assert data["status"] == "Stale data" and estimate is None
            self.had_stale = True
            return
        assert data["status"] == "Live"
        if not me["pit"]:
            assert estimate is None
            self.before |= self.t < self.entry
            self.after |= self.t >= self.exit
        if estimate:
            elapsed, work, released, holds = me["laneProgress"]
            assert elapsed >= 0 and me["pit"] and self.entry <= self.t < self.exit, (
                elapsed,
                me["pit"],
                self.entry,
                self.t,
                self.exit,
            )
            assert estimate["released"] == released and estimate["workMs"] == (
                work or None
            )
            assert estimate["holdMs"] == (sum(holds) if holds is not None else None)
            assert estimate["tick"] == self.raw["timingFrame"]
            self.frames += 1
        if self.t == int(self.row["forecastAt"]):
            assert estimate and estimate["released"] and estimate["tick"] == self.tick
            assert estimate["rank"] == int(self.row["timed"]), (
                estimate,
                self.row["timed"],
            )
            assert estimate["recovered"] == self.recovery
            self.seen = True

    async def receive_text(self):
        if self.seen and not self.had_stale:
            self.raw = dict(self.raw, ageMs=3000)
        else:
            self.advance()
        raise TimeoutError

    async def verify(self):
        with patch.object(server, "native_snapshot", lambda: self.raw):
            await server.live(self)
        assert self.before and self.seen and self.had_stale and self.after, (
            self.before,
            self.seen,
            self.had_stale,
            self.after,
        )
        assert self.store.trace.rejoin.dropped == 0
        with closing(sqlite3.connect(self.store.trace.rejoin.path)) as db:
            data = db.execute(
                "SELECT detail FROM rejoin_lane_prices WHERE recording=? AND tick=? AND epoch=?",
                (self.source.name, self.tick, int(self.row["epoch"])),
            ).fetchone()
            assert data and json.loads(data[0])["exitOrder"]["rank"] == int(
                self.row["timed"]
            )
            updates, error = rejoin_scores.live_recording(
                db,
                {"model": strategy_validation.model_id()},
                self.manifest,
                in_lane=True,
            )
            assert not error, error
            group = [
                q
                for q in updates
                if q["epoch"] == int(self.row["epoch"])
                and not q.get("gapRecovery")
                and q["lap"] == int(self.row["lap"])
            ]
            released = exit_scores.used_phases(
                group, {"entryMs": self.entry, "exitMs": self.exit}
            )["released"]
            assert (
                released["tick"] == self.tick
                and released["issuedT"] == released["t"] + 1
            )
        assert not server.app.state.live_subscribers
        return self.frames


async def smoke(trial, recordings):
    totals = Counter()
    for table in ("visits", "recovered"):
        with (trial / "rejoin" / "exit" / f"{table}.csv").open(
            encoding="utf-8-sig"
        ) as f:
            rows = [r for r in csv.DictReader(f) if r["phase"] == "released"]
        for row in rows:
            if recordings and row["id"] not in recordings:
                continue
            source = runner.audit.LIB / row["id"]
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
                    checks = Checks(source, store, stream, row)
                    print(row["id"], row["lap"], table, flush=True)
                    totals["frames"] += await checks.verify()
                    totals[table] += 1
    assert totals["frames"]
    print(dict(totals))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("--recording", action="append")
    args = parser.parse_args()
    asyncio.run(smoke(args.trial, args.recording))
