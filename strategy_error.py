"""Chronological, session-balanced race forecast errors from completed replays."""

import csv
from functools import lru_cache
from math import ceil
from pathlib import Path
from time import time_ns

HORIZONS = range(1, 101)
PROFILE = Path(__file__).parent / "data" / "strategy-errors-v1.csv"


def conditions(raw):
    rules = ".".join(map(str, raw.get("strategyRules", ())))
    distance = raw.get("sessionLength") or f"km{round(raw['totalLaps'] * raw['length'] / 50000)}"
    wet = max(0, min(2, raw["weather"] - 2))
    return (
        f"{raw['format']}/{rules}/{raw['sessionType']}/{distance}/{wet}/{raw['safety']}"
    )


def p75(values):
    return sorted(values)[ceil(len(values) * 0.75) - 1]


@lru_cache(maxsize=1)
def profiles():
    if not PROFILE.exists():
        return ()
    with PROFILE.open(encoding="utf-8-sig", newline="") as f:
        return tuple(
            (
                row["uid"],
                int(row["availableMs"]),
                row["conditions"],
                int(row["track"]),
                int(row["horizon"]),
                int(row["errorMs"]),
                int(row["tailMs"]),
            )
            for row in csv.DictReader(f)
        )


@lru_cache(maxsize=2048)
def prior(uid, start, context, track, horizon):
    rows = [
        (source, tr, ms, tail)
        for source, at, key, tr, h, ms, tail in profiles()
        if key == context and h == horizon and source != uid and at < start
    ]
    local = [(s, ms, tail) for s, tr, ms, tail in rows if tr == track]
    values = local if len(local) >= 2 else [(s, ms, tail) for s, _, ms, tail in rows]
    return (
        (
            p75([ms for _, ms, _ in values]),
            max(t for _, _, t in values),
            len(values),
            "track" if values is local else "pooled",
        )
        if len(values) >= 2
        else (None, None, len(values), "insufficient")
    )


def error_profile(raw, lap):
    recording = str(raw.get("recordingId", "")).partition("-")[0]
    start = raw.get("recordingStartedMs") or raw.get("recordingStartMs") or (
        int(recording) // 1000
        if recording.isdecimal()
        else time_ns() // 1_000_000 // 60000 * 60000
    )
    left = raw["totalLaps"] - lap + 1
    horizon = left
    key = (str(raw["uid"]), start, conditions(raw), raw["track"])
    pace, tail, n, scope = prior(*key, horizon)
    pit, pit_tail, m, pit_scope = prior(*key, 0)
    return {
        "horizon": horizon,
        "paceMs": pace,
        "paceTail": tail,
        "paceSessions": n,
        "paceScope": scope,
        "exitMs": pit,
        "exitTail": pit_tail,
        "exitSessions": m,
        "exitScope": pit_scope,
    }
