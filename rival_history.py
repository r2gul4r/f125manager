"""Store only relative AI stint lengths, scoped to the current career and distance."""

import json
from collections import defaultdict
from pathlib import Path
from statistics import median
from time import time_ns

from practice_programmes import season_key


def scope(raw):
    season = season_key(raw)
    rules = raw.get("strategyRules") or ()
    if (
        not season
        or not rules
        or not raw.get("sessionLength")
        or raw.get("sessionType") not in (15, 16, 17, 19, 20)
    ):
        return None
    scale = {4: 0.25, 5: 0.35, 6: 0.5, 7: 1}.get(raw["sessionLength"])
    if not scale or not raw.get("length") or not raw.get("totalLaps"):
        return None
    full_distance = raw["length"] * raw["totalLaps"] / scale
    return [
        season,
        list(rules),
        raw["sessionLength"],
        raw["sessionType"],
        full_distance < 180000,
    ]


def record(root, raw, closed_ms):
    key = scope(raw)
    total = raw.get("totalLaps")
    uid = str(raw.get("uid") or "")
    if not key or not total or not uid.isdecimal() or raw.get("spectating"):
        return
    ratios = defaultdict(list)
    for c in raw.get("cars", ()):
        history = c.get("stints", ())
        if (
            c["slot"] == raw.get("player")
            or not history
            or c["lap"] < total
            or c["result"] not in (2, 3)
            or c.get("pit")
            or len(history) != c["pitStops"] + 1
            or any(code not in (16, 17, 18) for _, code in history)
        ):
            continue
        previous = 0
        for i, (end, code) in enumerate(history[:-1]):
            at = end + 1
            if not previous < at < total:
                break
            if at - previous >= 3 and at not in c.get("neutralStops", ()):
                ratios[code, i, c["pitStops"]].append((at - previous) / total)
            previous = at
    # One vote per weekend cohort; raw pace and wear never leave the session.
    data = [
        [*bucket, median(values)]
        for bucket, values in ratios.items()
        if len(values) >= 3
    ]
    if data:
        folder = Path(root) / "rival-patterns"
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / (uid + ".json")
        if file.is_file():
            try:
                old = json.loads(file.read_bytes())
                if (old.get("scope")==key and old.get("patterns")==data
                        and old.get("weekend")==raw.get("weekendLink") and old.get("track")==raw.get("track")):
                    return
            except (ValueError, AttributeError):
                pass
        scratch = file.with_suffix(f".{time_ns()}.tmp")
        scratch.write_text(
            json.dumps(
                {
                    "scope": key,
                    "uid": uid,
                    "weekend": raw.get("weekendLink"),
                    "track": raw.get("track"),
                    "end": closed_ms,
                    "patterns": data,
                }
            ),
            encoding="utf8",
        )
        scratch.replace(file)


def load(root, raw, cutoff):
    key = scope(raw)
    if not key or not raw.get("weekendLink"):
        return {}
    cohorts = defaultdict(list)
    for path in sorted((Path(root) / "rival-patterns").glob("*.json")):
        try:
            data = json.loads(path.read_bytes())
            if (
                data["scope"] != key
                or data["uid"] == str(raw["uid"])
                or data["end"] >= cutoff
                or data["weekend"] == raw["weekendLink"]
            ):
                continue
            for tyre, i, count, ratio in data["patterns"]:
                if 0 < ratio < 1 and 0 <= i < count < 10:
                    cohorts[tyre, i, count].extend(
                        [ratio] * (2 if data["track"] == raw.get("track") else 1)
                    )
        except (OSError, ValueError, TypeError, KeyError):
            continue
    result = defaultdict(list)
    for (tyre, i, count), values in cohorts.items():
        result[tyre, i].append((count, median(values), min(len(values), 255)))
    return dict(result)
