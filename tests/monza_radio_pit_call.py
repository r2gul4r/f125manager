"""Verify the Monza one-stop radio call at entry, service and exit using a temporary GP database.

Pass the recording directory. Add --codex only to transmit the two marked
observations and the test question to the configured voice model.
"""

import argparse
import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
import gp_advisor
import server
from demo_strategy import Plan
from gp_advisor import AdvisorView, AsyncThread, GpAdvisor, gp_key
from voice.queries import pit_reading
from voice.speech import english_line


async def verify(source, use_codex):
    replay = f125_core.Replay(source)
    with TemporaryDirectory() as temp:
        service = GpAdvisor(Path(temp), keep_radio_warm=True)
        screen = AdvisorView(service)
        server.app.state.advisor = service
        server.app.state.microphone = SimpleNamespace(turn_key="replay")
        run_turn = AsyncThread.run
        try:
            for ms, expected in (
                (938795, "Plan A. Medium to hard on lap 12. Box in 2 laps."),
                (1140714, "Plan A. Medium to hard on lap 12. Box this lap."),
                (1140715, "Plan A. Medium to hard at this stop. You're in the pits."),
                (1156715, "Plan A. Medium to hard at this stop. You're in the pits."),
                (
                    1166041,
                    "Plan A. You're on hards. You're in the pits, no more stops scheduled.",
                ),
                (1166042, "Plan A. You're on hards. No more scheduled stops."),
            ):
                raw = dict(replay.advance(ms), ageMs=0, paused=False)
                await screen.prepare(
                    raw, source.parent, int(source.name.split("-")[0]) // 1000
                )
                frame = screen.render(raw, pit_ms=replay.pit_loss_ms)
                if ms == 938795:
                    row = next(p for p in frame["forecast"]["plans"] if p["id"] == "A")
                    car = next(c for c in raw["cars"] if c["slot"] == raw["player"])
                    plan = Plan("M", ()).confirm(
                        {"start": "M", "stops": row["stops"]},
                        frame["lap"],
                        frame["totalLaps"],
                    )
                    service.commit(
                        gp_key(raw, False),
                        frame["session"],
                        plan,
                        decision=(frame["lap"], car["currentMs"], "A"),
                    )
                    frame = screen.render(raw, pit_ms=replay.pit_loss_ms)
                cmd = {
                    "key": "replay",
                    "session": frame["session"],
                    "question": "우리 플랜 뭐야?",
                }
                answer = (await gp_advisor.live_radio(cmd, raw, frame))["speech"]
                print(ms, frame["lap"], answer, flush=True)
                assert answer == expected and english_line(answer) == answer
                reason_cmd = {**cmd, "question": "왜 지금 피트 들어가야 해?"}
                why = (await gp_advisor.live_radio(reason_cmd, raw, frame))["speech"]
                expected_why = (
                    "You're already in the pits." if frame["cars"][frame["player"]]["pit"]
                    else "Plan A has no further stops scheduled." if ms == 1166042
                    else "It's the scheduled lap 12 stop for hards in Plan A."
                )
                assert why == expected_why and english_line(why) == why
                if ms in (1140714, 1166042):
                    car = frame["cars"][frame["player"]]
                    print("Pit call basis", ms, car["tyre"], car["age"], why, flush=True)
                    print("Requested measurements", pit_reading(frame, "scheduleWear"), pit_reading(frame, "schedulePace"), flush=True)
                if use_codex and ms in (1140714, 1166042):
                    question = "Based on the stop I confirmed, do I still need to pit, and why?"
                    sent = False

                    async def once(thread, *args, **kwargs):
                        nonlocal sent
                        assert not sent, "Only one model call per replay point"
                        sent = True
                        return await run_turn(thread, *args, **kwargs)

                    with patch.object(AsyncThread, "run", once):
                        turn = await service.propose(
                            gp_key(raw, False),
                            frame,
                            time_ns() // 1000000,
                            radio={"driverQuestion": question},
                        )
                    assert "strategyRequest" not in turn and english_line(
                        turn["speech"]
                    )
                    print("Luna", ms, turn["speech"], flush=True)
        finally:
            await service.close_radio()


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("source", type=Path)
    cli.add_argument("--codex", action="store_true")
    args = cli.parse_args()
    asyncio.run(verify(args.source.resolve(), args.codex))
