"""Post-hoc pit overlap diagnostic. This module never runs in the engineer.

Use Python 3.14+ for zstd after rejoin_scores.py. Read only original UDP between
the paired forecast and verified pit exit. A lane entry is not proof of service.
"""

import argparse
import csv
import json
import struct
from bisect import bisect_right
from collections import Counter
from hashlib import sha256
from pathlib import Path

from udp_scan import HEADER, RECORD, WIRE, chunk_bytes

ROOT = Path(__file__).resolve().parents[1]


def window(src, manifest, first, last):
    # Seek by recording clock, not the game clock (pauses and flashbacks).
    def start(i):
        return RECORD.unpack_from(chunk_bytes(src / f"{i:08}.zst"), 8)[0]

    chunks = range(manifest["chunks"])
    i = max(0, bisect_right(chunks, first - 1, key=start) - 1)
    fmt, uid = manifest["format"], int(manifest["uid"])
    for idx in chunks[i:]:
        data = chunk_bytes(src / f"{idx:08}.zst")
        pos = 8
        while pos < len(data):
            at, size = RECORD.unpack_from(data, pos)
            begin = pos + RECORD.size
            pos = begin + size
            if pos > len(data):
                raise ValueError("Truncated packet")
            if at > last:
                return
            if (
                at >= first
                and size == WIRE[fmt][2]
                and HEADER.unpack_from(data, begin) == (fmt, 1, 2, uid)
            ):
                yield at, data[begin:pos]


def inside(packet, slot):
    offset = 29 + slot * 57
    return packet[offset + 46] == 1 or packet[offset + 34] == 2


def overlap(frames, quote, visit):
    """Verify both end frames. Gaps and non-surviving branches stay unidentified."""
    slot = quote["slot"]
    prices = dict(quote["prices"])
    slots = [n for n in range(24) if quote["mask"] & (1 << n)]
    entered = {}
    entry = False
    prev = None
    sampled = None
    for at, packet in frames:
        clock, tick = struct.unpack_from("<fI", packet, 15)
        if prev is None:
            if tick != quote["tick"] or at > quote["t"]:
                continue
            sampled = at
            if inside(packet, slot) or packet[29 + slot * 57 + 33] != quote["lap"]:
                return {"check": "unmatched_player"}
        if packet[27] != slot or (
            prev is not None and (tick < prev[0] or not 0 <= clock - prev[1] <= 2)
        ):
            return {"check": "stream_change"}
        if prev is None and any(inside(packet, s) for s in slots):
            return {"check": "prior_entry"}
        prev = tick, clock
        if at == visit["entryMs"] and inside(packet, slot):
            entry = True
        for s in slots:
            if inside(packet, s):
                entered.setdefault(s, at)
        if entry and at == visit["exitMs"] and not inside(packet, slot):
            if packet[29 + slot * 57 + 32] != visit["actual"]:
                continue
            # A rival stopping but still ahead of us cannot explain a gained place.
            behind = [
                s
                for s in slots
                if packet[29 + s * 57 + 32] > visit["actual"]
                and packet[29 + s * 57 + 45] == 2
            ]
            return {
                "check": "observed",
                "sampleMs": sampled,
                "exposed": len(slots),
                "priced": len(prices),
                "laneEntries": len(entered),
                "entriesPriced": sum(s in prices for s in entered),
                "behindAtExit": len(behind),
                "enteredAndBehind": sum(s in entered for s in behind),
                "entriesMsFromPlayer": json.dumps(
                    {s: t - visit["entryMs"] for s, t in entered.items()}
                ),
                "pricesPct": json.dumps(prices),
                "behindSlots": json.dumps(behind),
            }
    return {"check": "unmatched_frames"}


def audit(trial, library):
    out = trial / "rejoin"
    with (out / "visits.csv").open(encoding="utf-8-sig", newline="") as src:
        paired = [
            r
            for r in csv.DictReader(src)
            if r["status"] == "scored" and r["horizonMs"] == "0"
        ]
    results = []
    for row in paired:
        src = library / row["id"]
        payload = (src / "manifest.json").read_bytes()
        run = json.loads((trial / (row["id"] + ".json")).read_bytes())
        if sha256(payload).hexdigest() != run["manifest"]:
            raise ValueError("Recording has changed")
        visit = {
            k: int(row[k])
            for k in (
                "t",
                "tick",
                "epoch",
                "entryMs",
                "exitMs",
                "actual",
                "base",
                "trial",
                "lap",
                "track",
            )
        }
        [quote] = [
            p
            for p in run["rejoinShadow"]
            if all(p[k] == visit[k] for k in ("epoch", "tick", "t"))
        ]
        frames = window(
            src, json.loads(payload), max(0, visit["t"] - 2000), visit["exitMs"]
        )
        result = overlap(frames, quote, visit)
        results.append(
            {
                "id": row["id"],
                "class": row["class"],
                **visit,
                "expectedGain": row["expectedGain"],
                "serviceMs": row["serviceMs"],
                **result,
            }
        )
    with (out / "overlap.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=list(dict.fromkeys(k for r in results for k in r))
        )
        writer.writeheader()
        writer.writerows(results)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    rows = audit(parser.parse_args().trial, ROOT / "data/recordings")
    print("Lane overlap checks", dict(Counter(r["check"] for r in rows)))
