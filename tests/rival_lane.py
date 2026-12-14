"""Offline current-lap pit entry labels, independent of the strategy model.

Use the app venv or Python 3.14+. A lap with no observed end is censored.
Only the post-run scorer reads these files.
"""

import argparse
import json
import math
import struct
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from hashlib import sha256
from pathlib import Path

from udp_scan import HEADER, RECORD, WIRE, chunk_bytes

LIB = Path(__file__).resolve().parents[1] / "data/recordings"
CLOCK = struct.Struct("<fII")


def frames(folder, m):
    fmt, uid = m["format"], int(m["uid"])
    slots = 24 if fmt == 2026 else 22
    stop = 29 + 57 * slots
    last = None
    previous = None
    for i in range(m["chunks"]):
        data = chunk_bytes(folder / f"{i:08}.zst")
        pos = 8
        while pos < len(data):
            at, size = RECORD.unpack_from(data, pos)
            start = pos + RECORD.size
            pos = start + size
            if pos > len(data):
                raise ValueError("Truncated packet")
            if size != WIRE[fmt][2] or HEADER.unpack_from(data, start) != (
                fmt,
                1,
                2,
                uid,
            ):
                continue
            clock, tick, overall = CLOCK.unpack_from(data, start + 15)
            if last and overall < last[2]:
                continue
            # Observing a lap before AND after the price is required. Never
            # carry an entry backwards across a rewind, restart or data gap.
            reset = last is not None and (
                tick < last[1] or not 0 <= clock - last[0] <= 2 or at < last[3]
            )
            if not math.isfinite(clock):
                last = previous = None
                yield at, tick, True, None
                continue
            last = clock, tick, overall, at
            state = tuple(
                data[start + 29 + offset : start + stop : 57]
                for offset in (33, 34, 35, 45, 46)
            )
            if reset or previous != state:
                yield at, tick, reset, state
            previous = state


def labels(n, stream):
    # Per slot: half-open intervals [first observed racing sample, event).
    # This deliberately does not require the car to finish the entire GP.
    running = [None] * n
    output = [[] for _ in range(n)]
    for at, tick, reset, state in stream:
        if reset:
            running = [None] * n
        if state is None:
            continue
        for slot, (lap, pit, visits, result, timer) in enumerate(
            zip(*state, strict=True)
        ):
            prev = running[slot]
            inside = pit == 2 or timer == 1
            if prev is not None:
                start, number, first_tick, before = prev
                if inside or result != 2 or lap != number or visits != before:
                    if result == 2 and inside and lap == number:
                        output[slot].append((start, at, number, first_tick, tick, 1))
                    elif (
                        result == 2
                        and lap == number + 1
                        and not inside
                        and visits == before
                        and pit == 0
                    ):
                        output[slot].append((start, at, number, first_tick, tick, 0))
                    running[slot] = None
            if not running[slot] and lap and result == 2 and pit == 0 and not inside:
                running[slot] = (at, lap, tick, visits)
    return output


def read_recording(folder):
    payload = (folder / "manifest.json").read_bytes()
    m = json.loads(payload)
    if folder.name != m["id"] or m["format"] not in (2025, 2026):
        raise ValueError("Unexpected recording identity or format")
    rows = labels(24 if m["format"] == 2026 else 22, frames(folder, m))
    return {"manifest": sha256(payload).hexdigest(), "slots": rows}


def scan(path, out):
    r = json.loads(path.read_bytes())
    if r["kind"] not in (15, 16, 17, 19, 20):
        return 0
    data = read_recording(LIB / path.stem)
    if data["manifest"] != r["manifest"]:
        raise ValueError("Modified manifest")
    (out / path.name).write_text(
        json.dumps(data, separators=(",", ":")),
        encoding="utf8",
    )
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    args.out.mkdir(exist_ok=False, parents=True)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        print(
            "Race files",
            sum(
                pool.map(
                    partial(scan, out=args.out), sorted(args.runs.glob("[0-9]*-*.json"))
                )
            ),
        )
