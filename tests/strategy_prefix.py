"""Negative control: physically truncate compressed UDP just before each observed entry.

Run with Python 3.14+ for stdlib zstd. Only the scoring child imports the app venv.
python tests/strategy_prefix.py output/my-run --engine .venv/Scripts/python.exe
"""

import argparse
import hashlib
import json
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from udp_scan import RECORD, chunk_bytes

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    zstd = None

ROOT = Path(__file__).resolve().parents[1]


def truncate(src, folder, cutoff):
    if zstd is None:
        raise RuntimeError(
            "Use Python 3.14+ to cut zstd packets. The scoring child uses the app venv."
        )

    original = (src / "manifest.json").read_bytes()
    m = json.loads(original)
    count = packets = 0
    last = None
    folder.mkdir()
    for i in range(m["chunks"]):
        file = src / f"{i:08}.zst"
        data = chunk_bytes(file)
        pos = 8
        while pos < len(data):
            at, size = RECORD.unpack_from(data, pos)
            if at > cutoff:
                break
            pos += RECORD.size + size
            if pos > len(data):
                raise ValueError("Truncated original packet")
            last = at
            packets += 1
        if pos > 8:
            (folder / file.name).write_bytes(
                file.read_bytes() if pos == len(data) else zstd.compress(data[:pos])
            )
            count += 1
        if pos < len(data):
            break
    if not count:
        raise ValueError("No packet before entry")
    m.update(
        durationMs=cutoff,
        chunks=count,
        packets=packets,
        stops=[],
        fieldObservations=[],
        epoch=1,
    )
    (folder / "manifest.json").write_text(json.dumps(m), encoding="utf8")
    return last, hashlib.sha256(original).hexdigest()


def compare(full, prefix, cutoff):
    if (
        prefix.get("official")
        or prefix["errors"]
        or prefix["ticks"] != cutoff // 400 + 1
    ):
        raise ValueError("Ineligible prefix")
    for field in ("id", "model", "protocol", "excludedSeeds"):
        if prefix[field] != full[field]:
            raise ValueError("Different " + field)
    checked = {}
    for field in (
        "commits",
        "alerts",
        "radioLinks",
        "lapStats",
        "rivalDigests",
        "mfdRequests",
        "rejoinShadow",
        "laneUpdates",
        "delayReviews",
        "reactionReviews",
        "rankBooks",
    ):
        if (
            field in ("rejoinShadow", "laneUpdates", "delayReviews", "reactionReviews", "rankBooks")
            and field not in full
            and field not in prefix
        ):
            continue
        expected = [
            p
            for p in full[field]
            if (p["t"] if isinstance(p, dict) else p[0]) <= cutoff
        ]
        if expected != prefix[field]:
            raise ValueError(f"Future-dependent output or replay drift: {field}")
        checked[field] = len(expected)
    if sum(r[1] for r in prefix["rivalDigests"]) != prefix["rivalForecasts"]:
        raise ValueError("Incomplete evidence for rival predictions")
    return dict(checked, rivalPrices=prefix["rivalForecasts"])


def check(job):
    engine, file, entry, lap = job
    run = json.loads(file.read_bytes())
    cutoff = (entry - 1) // 400 * 400
    info = {"id": run["id"], "entry": entry, "lap": lap, "cutoff": cutoff}
    if cutoff < 0:
        return dict(info, status="no_prefix")
    with TemporaryDirectory(prefix="race-prefix-") as tmp:
        folder = Path(tmp) / run["id"]
        src = ROOT / "data/recordings" / folder.name
        last, signature = truncate(src, folder, cutoff)
        if signature != run["manifest"] or last is None or last >= entry:
            raise ValueError("Different packet stream")
        proc = subprocess.run(
            [
                str(engine),
                str(Path(__file__).resolve()),
                "--check",
                str(folder),
                str(file.resolve()),
            ],
            check=False,
            text=True,
            capture_output=True,
            cwd=ROOT,
        )
        if proc.returncode:
            return dict(info, status="failed", error=proc.stderr[-650:])
        evidence = json.loads(proc.stdout)
        # Two empty outputs are a coverage gap, not a successful prediction check.
        status = "matched" if any(evidence.values()) else "no_forecasts"
        return dict(info, lastRawMs=last, status=status, **evidence)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument(
        "--engine", type=Path, default=ROOT / ".venv/Scripts/python.exe"
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--recording", action="append")
    parser.add_argument(
        "--rival-restarts",
        action="store_true",
        help="Cut at the first and last verified rival restart probe, even with no lane visits",
    )
    parser.add_argument(
        "--lane-release",
        action="store_true",
        help="Cut on the first observed end of service in each pit visit",
    )
    args = parser.parse_args()
    if args.rival_restarts and args.lane_release:
        parser.error("Choose one type of prefix check")
    jobs = []
    for path in sorted(args.run.glob("[0-9]*-*.json")):
        if args.recording and path.stem not in args.recording:
            continue
        run = json.loads(path.read_bytes())
        if run.get("protocol") != "blind-400ms-v1" or "rivalDigests" not in run:
            raise ValueError("Require a blind run with pre-outcome logs")
        if args.lane_release:
            seen = set()
            for row in run.get("laneUpdates", ()):
                projection = row["exitOrder"]
                key = row["epoch"], projection["anchor"]
                me = next(c for c in projection["cars"] if c[0] == row["slot"])
                if me[10] == 3 and key not in seen:
                    seen.add(key)
                    jobs.append((args.engine.resolve(), path, row["t"] + 1, row["lap"]))
            continue
        if args.rival_restarts:
            probes = [q for q in run["rejoinShadow"] if q.get("entryRestarts")]
            if probes:
                for i in sorted({0, len(probes) - 1}):
                    q = probes[i]
                    jobs.append((args.engine.resolve(), path, q["t"] + 1, q["lap"]))
            continue
        for visit in (run.get("review") or {}).get("pits", []):
            jobs.append((args.engine.resolve(), path, visit["entryMs"], visit["lap"]))
    if not jobs:
        raise SystemExit(
            "No verified restarts" if args.rival_restarts else "No physical visits"
        )
    results = []
    with ThreadPoolExecutor(args.workers) as pool:
        for i, row in enumerate(pool.map(check, jobs), 1):
            if args.rival_restarts or args.lane_release:
                row["throughMs"] = row.pop("entry") - 1
                if not row.get("laneUpdates" if args.lane_release else "rejoinShadow"):
                    row["status"] = "failed"
            results.append(row)
            if i % 5 == 0 or row["status"] != "matched":
                print(i, len(jobs), row, flush=True)
    label = "restart-prefixes.json" if args.rival_restarts else "prefixes.json"
    if args.lane_release:
        label = "lane-release-prefixes.json"
    dest = args.run / ("selected-" + label if args.recording else label)
    dest.write_text(json.dumps(results, indent=2), encoding="utf8")
    counts = Counter(r["status"] for r in results)
    print(
        "Restart probes" if args.rival_restarts else "Visits",
        len(results),
        dict(counts),
    )
    if counts["failed"] or not counts["matched"]:
        raise SystemExit("Prefix check failed")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--check"]:
        import strategy_replay

        raw = strategy_replay.replay(Path(sys.argv[2]) / "manifest.json")
        print(
            json.dumps(
                compare(
                    json.loads(Path(sys.argv[3]).read_bytes()),
                    json.loads(json.dumps(raw)),
                    raw["durationMs"],
                )
            )
        )
    else:
        main()
