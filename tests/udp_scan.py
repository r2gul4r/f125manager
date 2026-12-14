"""Scan the published F125RAW1 prefix offline with stdlib zstd or the app venv."""

import argparse
import json
import struct
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

if sys.version_info >= (3, 14):
    from compression.zstd import ZstdDecompressor
else:
    from f125_core import decode_recording_chunk

LIMIT = 512 * 1024 + 65535 + 32
WIRE = {
    2025: (
        1349,
        753,
        1285,
        45,
        1284,
        1133,
        1352,
        1239,
        1042,
        954,
        1041,
        1460,
        231,
        273,
        101,
        1131,
    ),
    2026: (
        1325,
        926,
        1399,
        45,
        1470,
        1233,
        1448,
        1445,
        1134,
        1062,
        1133,
        1460,
        231,
        273,
        104,
        1231,
        269,
    ),
}
RECORD = struct.Struct("<QH")
HEADER = struct.Struct("<H3xBBQ")
RACE = {15, 16, 17}


def chunk_bytes(path: Path) -> bytes:
    if sys.version_info < (3, 14):
        with path.open("rb") as f:
            data = f.read(LIMIT * 2 + 1)
        try:
            return decode_recording_chunk(data)
        except OSError as exc:
            raise ValueError(f"Invalid chunk {path}") from exc

    else:
        decoder = ZstdDecompressor()
        with path.open("rb") as f:
            data = decoder.decompress(f.read(LIMIT * 2), LIMIT + 1)
            if (
                len(data) > LIMIT
                or not decoder.eof
                or decoder.unused_data
                or f.read(1)
                or not data.startswith(b"F125RAW1")
            ):
                raise ValueError(f"Invalid chunk {path}")
        return data


def scan(directory: Path):
    manifest = json.loads((directory / "manifest.json").read_bytes())
    fmt = manifest["format"]
    uid = int(manifest["uid"])
    lengths = WIRE[fmt]
    slots = 24 if fmt == 2026 else 22
    packets: Counter[int] = Counter()
    events: Counter[str] = Counter()
    other: Counter[str] = Counter()
    invalid: Counter[str] = Counter()
    values: Counter[str] = Counter()
    for index in range(manifest["chunks"]):
        path = directory / f"{index:08}.zst"
        data = chunk_bytes(path)
        pos = 8
        while pos < len(data):
            if pos + RECORD.size > len(data):
                raise ValueError(f"Truncated record header {path}")
            _, n = RECORD.unpack_from(data, pos)
            start = pos + RECORD.size
            pos = start + n
            if pos > len(data):
                raise ValueError(f"Truncated datagram {path}")
            if n < 29:
                invalid["short header"] += 1
                continue
            version, rev, pid, session = HEADER.unpack_from(data, start)
            if (
                version != fmt
                or session != uid
                or pid >= len(lengths)
                or lengths[pid] != n
                or rev != 1
            ):
                invalid[f"{version}/v{rev}/id{pid}/{n}/uidMatch={session == uid}"] += 1
                continue
            packets[pid] += 1
            if pid == 3:
                code = data[start + 29 : start + 33].decode("ascii", "replace")
                events[code] += 1
                if code in ("PMEN", "RTMT", "COLL"):
                    offset = {"PMEN": 33, "RTMT": 34, "COLL": 35}[code]
                    if fmt == 2026 or code == "RTMT":
                        values[f"{code}[{data[start + offset]}]"] += 1
                if (
                    code in ("FTLP", "SPTP")
                    and struct.unpack_from("<f", data, start + 34)[0] > 0
                ):
                    values[code + "_positive"] += 1
                if code in ("COLL", "OVTK"):
                    player = data[start + 27]
                    pair = data[start + 33 : start + 35]
                    if player >= slots or max(pair) >= slots or pair[0] == pair[1]:
                        other["unclassified_" + code] += 1
                    elif player not in pair:
                        other[code] += 1
            elif pid == 15:
                laps = data[start + 29]
                if 0 < laps <= 50 and any(
                    0 < v <= slots for v in data[start + 31 : start + 31 + laps * slots]
                ):
                    values["lapPositionsWithRank"] += 1
            elif pid == 16:
                slot = data[start + 27]
                if slot < slots:
                    i = start + 29 + slot * 10
                    if data[i + 8] == 1:
                        values["playerReg2026"] += 1
                        if data[i] == 1:
                            values["playerStraightMode"] += 1
                        if data[i + 5] == 1:
                            values["playerOvertakeActive"] += 1
    count = sum(packets.values()) + sum(invalid.values())
    return {
        "recording": directory.name,
        "format": fmt,
        "session": manifest.get("sessionType"),
        "track": manifest.get("track"),
        "chunks": manifest["chunks"],
        "declared": manifest["packets"],
        "actual": count,
        "packets": packets,
        "events": events,
        "other": other,
        "values": values,
        "invalid": invalid,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("data/recordings"))
    parser.add_argument(
        "--out", type=Path, default=Path("output/udp-audit/recordings.json")
    )
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    paths = sorted(m.parent for m in args.root.glob("*/manifest.json"))
    if not paths:
        parser.error("no manifests")
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        rows = []
        for row in pool.map(scan, paths):
            rows.append(row)
            if len(rows) % 25 == 0:
                print(len(rows), "/", len(paths), flush=True)
    args.out.parent.mkdir(exist_ok=True, parents=True)
    args.out.write_text(json.dumps(rows, sort_keys=True, indent=2), encoding="utf-8")
    print("recordings", len(rows), "packets", sum(row["actual"] for row in rows))
    for key in ["packets", "events", "other", "invalid", "values"]:
        print(key, sum((Counter(row[key]) for row in rows), Counter()))
    print("count differences", sum(row["actual"] != row["declared"] for row in rows))


if __name__ == "__main__":
    main()
