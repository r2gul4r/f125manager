"""Replay automatic commits with an isolated database and no game or audio output."""

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
import server
from race_strategy import AdvisorView, RacePlanStore


def review(path):
    with TemporaryDirectory() as directory:
        service = RacePlanStore(directory)
        server.app.state.advisor = service
        view = AdvisorView(service, directions=True)
        game = Mock()
        replay = f125_core.Replay(path)
        decisions = []
        checkpoints = 0
        for ms in [*range(0, replay.duration_ms, 20_000), replay.duration_ms]:
            raw = replay.advance(ms)
            if raw.get("paused") or raw.get("spectating") or not raw.get("cars"):
                continue
            raw["ageMs"] = 0
            frame = view.render(raw, pit_ms=replay.pit_loss_ms)
            if not frame:
                continue
            if server.apply_direction_update(raw, frame, sync=game):
                after = view.render(raw, pit_ms=replay.pit_loss_ms)
                assert not server.apply_direction_update(raw, after, sync=game), (
                    path.name,
                    ms,
                )
                if frame.get("stintCheckpoint"):
                    checkpoints += 1
                else:
                    decisions.append(
                        {
                            "lap": frame["lap"],
                            "epoch": raw["epoch"],
                            "start": after["plan"]["start"],
                            "fitted": after["cars"][after["player"]]["tyre"],
                            "stops": after["acceptedStops"],
                            "reason": frame.get("updateReason"),
                        }
                    )
        return {
            "recording": path.name,
            "decisions": decisions,
            "checkpoints": checkpoints,
        }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("library", type=Path)
    p.add_argument("--since", default="")
    p.add_argument("--output", type=Path)
    args = p.parse_args()
    races = [
        f.parent
        for f in sorted(args.library.glob("*/manifest.json"), reverse=True)
        if f.parent.name > args.since
        and json.loads(f.read_bytes()).get("sessionType") in (15, 16, 17, 19, 20)
    ]
    results = []
    with ProcessPoolExecutor(max_workers=4) as pool:
        for row in pool.map(review, races):
            results.append(row)
            print(
                row["recording"], len(row["decisions"]), row["checkpoints"], flush=True
            )
    if args.output:
        args.output.write_text(json.dumps(results, indent=2), encoding="utf-8")
