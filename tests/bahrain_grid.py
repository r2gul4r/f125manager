"""Replay Bahrain FP1 and the stationary race grid."""

import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
from race_strategy import AdvisorView, RacePlanStore


async def check(directory):
    root = Path("data/recordings")
    race = root / "1794711347679644-450152b3f1f6e1fc"
    clock = int(race.name.split("-")[0]) // 1000
    reader = f125_core.Replay(race)
    raw = reader.advance(17000)
    view = AdvisorView(RacePlanStore(directory), replay=True)
    await view.prepare(raw, root, clock)
    grid = view.render(raw)
    assert grid["mode"] == "grid" and not grid["canPlan"]
    assert not grid.get("preRace") and not grid.get("forecast") and grid["dduStrategyPhase"] == "grid"
    assert not grid.get("practiceRaceFuelKg")
    assert view.render(reader.advance(25000))["mode"] == "race"


if __name__ == "__main__":
    with TemporaryDirectory() as scratch:
        asyncio.run(check(scratch))
