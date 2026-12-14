"""Replay immutable UDP samples through the live policy, never send keyboard/audio."""

import argparse
import hashlib
import io
import json
import pickle
import sqlite3
import sys
import zlib
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import f125_core
import rival_history
import server
from live_timing import legal_finish, pit_laps, running_pace
from practice_sim import meeting, player, strategy_profiles
from race_life import restart_chart
from race_strategy import AdvisorView, RacePlanStore, gp_key
from strategy_review import review as evaluate
from weekend_plan import WeekendPlans, preview_chart

LIB = Path("data/recordings")
OUT = Path("output/weekend-audit")
DB = (LIB / "gp-strategy.sqlite3").resolve().as_uri() + "?mode=ro"


class SnapshotReader(pickle.Unpickler):
    def find_class(self, module, name):
        raise pickle.UnpicklingError("Only primitive UDP data allowed")


def snapshots(path, manifest, refresh):
    key = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    cache = OUT / (path.parent.name + "-" + key + ".snap")
    if refresh or not cache.exists():
        stream = f125_core.Replay(path.parent)
        previous = None
        last = -20000
        chunks = []
        for t in [*range(0, stream.duration_ms, 4000), stream.duration_ms]:
            raw = stream.advance(t)
            me = player(raw)
            if (
                not me
                or raw.get("paused")
                or raw.get("spectating")
                or raw.get("sessionType") not in (15, 16, 17, 19, 20)
            ):
                continue
            sig = (
                raw["epoch"],
                me["lap"],
                me.get("pit"),
                me.get("compound"),
                raw["safety"],
                raw["weather"],
                me["result"],
                me.get("flag"),
                sum(c["pitStops"] for c in raw["cars"]),
            )
            if previous != sig or t - last >= 20000 or t == stream.duration_ms:
                chunks.append((t, raw))
                last, previous = t, sig
        cache.write_bytes(
            zlib.compress(pickle.dumps((stream.pit_loss_ms, chunks), protocol=5), 1)
        )
    return SnapshotReader(io.BytesIO(zlib.decompress(cache.read_bytes()))).load()


def inputs(raw, before):
    with closing(sqlite3.connect(DB, uri=True)) as db:
        runs = [
            json.loads(r)
            for (r,) in db.execute(
                """SELECT data FROM programme_runs WHERE weekend=? AND end_ms<?
                   AND uid<>? AND json_extract(data,'$.source')='ddu'
                   AND COALESCE(json_extract(data,'$.invalidatedMs'),?)>=?
                   ORDER BY end_ms, rowid""",
                (meeting(raw), before, str(raw["uid"]), before, before),
            )
        ]
        names = dict(
            db.execute(
                "SELECT uid,json_extract(summary,'$.sessionName') FROM sessions WHERE gp=?",
                (gp_key(raw, False),),
            )
        )
    prior = {}
    for p in sorted(LIB.glob("[0-9]*-*")):
        stamp, _, uid = p.name.partition("-")
        if stamp.isdecimal() and len(uid) == 16:
            prior.setdefault(str(int(uid, 16)), int(stamp) // 1000)
    name = max(
        (
            (t, names[u])
            for u, t in prior.items()
            if u in names and t < min(before, prior.get(str(raw["uid"]), before))
        ),
        default=(0, None),
    )[1]
    kind = (
        "sprint"
        if name in ("SQ1", "SQ2", "SQ3", "Sprint qualifying")
        else "race"
        if name in ("Q1", "Q2", "Q3", "Qualifying", "One-shot qualifying")
        else None
    )
    return runs, kind


def review(args):
    path, refresh = args
    m = json.loads(path.read_bytes())
    pit, samples = snapshots(path, m, refresh)
    row = {
        "id": path.parent.name,
        "track": m["track"],
        "frames": len(samples),
        "priced": 0,
        "decisions": [],
        "errors": [],
        "pace": [],
        "checkpoints": 0,
        "flags": [],
        "finish": None,
    }
    with TemporaryDirectory() as directory:
        service = RacePlanStore(directory)
        service.observe = lambda *_: None
        server.app.state.advisor = service
        view = AdvisorView(service, directions=True)
        game = Mock()
        pending = {}
        for t, raw in samples:
            raw["ageMs"] = 0

            if not view.weekend:
                runs, view.grid_kind = inputs(raw, m["startedMs"])
                view.weekend = (meeting(raw), raw["uid"], None)
                view.rival_patterns = rival_history.load(LIB,raw,m["startedMs"])
                view.results = runs
                view.profiles = strategy_profiles(runs)
                row.update(fp=len(runs), laps=raw["totalLaps"])
                if runs and not meeting(raw).startswith("session/"):
                    draft = OUT / (row["id"] + ".pre.json")
                    if not draft.exists() or refresh:
                        data = WeekendPlans.recorded(
                            LIB / "gp-strategy.sqlite3",
                            meeting(raw),
                            str(runs[0]["session"]),
                            str(raw["uid"]),
                        )
                        draft.write_text(json.dumps(data), encoding="utf-8")
                    before = preview_chart(
                        json.loads(draft.read_bytes()), runs, pit, None
                    )
                    service.chain.remember(meeting(raw), "race", before)
                    row["preview"] = [(s["tyre"], s["end"]) for s in before["segments"]]
            me = player(raw)
            lap = me["lap"]
            prev = pending.pop((raw["epoch"], lap - 1), None)
            if (
                prev
                and me["lastMs"]
                and lap - 1 not in pit_laps(raw, me)
                and lap - 1 not in me.get("slowLaps", ())
            ):
                row["pace"].append(abs(me["lastMs"] - prev))
            pace = running_pace(
                me, raw["length"], pit_laps(raw, me), raw.get("sectorStarts")
            )[0]
            if pace and lap > 1 and not me["pit"] and me["currentMs"] < 20000:
                pending.setdefault((raw["epoch"], lap), pace)
            f = view.render(raw, pit_ms=pit)
            if not f:
                continue
            if me["result"] == 3:
                row["finish"] = me["position"]
            if f.get("dduStrategyPhase") == "red" and not row.get("restart"):
                chart = restart_chart(raw, f, view.profiles, pit)
                row["restart"] = [
                    (s["tyre"], s["end"]) for s in (chart or {}).get("segments", ())
                ]
            if f["flag"] not in row["flags"]:
                row["flags"].append(f["flag"])
            if f.get("forecast"):
                row["priced"] += 1
                for opt in f["forecast"]["plans"]:
                    ns = [s["lap"] for s in opt["stops"]]
                    if (
                        ns != sorted(set(ns))
                        or any(n < lap or n >= raw["totalLaps"] for n in ns)
                        or sum(opt["timeCostsMs"].values()) != opt["remainingMs"]
                        or opt["remainingMs"] <= 0
                    ):
                        row["errors"].append([t, lap, "cost or laps"])
            if server.apply_direction_update(raw, f, sync=game):
                if f.get("openingPlan"):
                    row["origin"] = f["openingPlan"]["source"]
                after = view.render(raw, pit_ms=pit)
                context = {**raw, "requiredTyres": f.get("requiredTyres", ())}
                if view.grid_kind:
                    context["raceKind"] = view.grid_kind
                if not f.get("stintCheckpoint") and not legal_finish(
                    context, me, after["acceptedStops"]
                ):
                    row["errors"].append([t, lap, "regulation"])
                if server.apply_direction_update(raw, after, sync=game):
                    row["errors"].append([t, lap, "repeat commit"])
                if f.get("stintCheckpoint"):
                    row["checkpoints"] += 1
                else:
                    row["decisions"].append(
                        {
                            "t": t,
                            "lap": lap,
                            "epoch": raw["epoch"],
                            "reason": f.get("updateReason"),
                            "stops": after.get("acceptedStops"),
                            "position": me["position"],
                            "rank": after.get("acceptedFinishPosition"),
                            "hold": f.get("acceptedFinishPosition"),
                            "fitted": me.get("compound"),
                            "flag": f["flag"],
                        }
                    )
        if samples:
            with closing(sqlite3.connect(service.path)) as db:
                decisions = db.execute(
                    "SELECT lap,clock,label,plan FROM plan_decisions WHERE superseded IS NULL ORDER BY rowid"
                ).fetchall()
            row["outcome"] = evaluate(samples[-1][1], decisions)
    return row


def summary(rows):
    errors = sorted(n for r in rows for n in r["pace"])
    return {
        "files": len(rows),
        "tracks": len({r["track"] for r in rows}),
        "timed": sum(bool(r["frames"]) for r in rows),
        "priced": sum(bool(r["priced"]) for r in rows),
        "frames": sum(r["frames"] for r in rows),
        "calls": sum(bool(r["decisions"]) for r in rows),
        "finishes": sum(bool(r["finish"]) for r in rows),
        "checkpoints": sum(r["checkpoints"] for r in rows),
        "errors": sum(len(r["errors"]) for r in rows),
        "paceN": len(errors),
        "paceMedian": errors[len(errors) // 2] if errors else None,
        "paceP90": errors[len(errors) * 9 // 10] if errors else None,
        "reasons": Counter(d["reason"] for r in rows for d in r["decisions"]),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    races = [
        p
        for p in sorted(LIB.glob("*/manifest.json"))
        if json.loads(p.read_bytes()).get("sessionType") in (15, 16, 17, 19, 20)
    ]
    with ProcessPoolExecutor(max_workers=7) as pool:
        rows = list(pool.map(review, [(p, args.refresh) for p in races]))
    info = summary(rows)
    if args.stage != "00":
        baseline = json.loads((OUT / "00.json").read_bytes())["rows"]
        assert [(r["id"], r["frames"]) for r in rows] == [
            (r["id"], r["frames"]) for r in baseline
        ]
        info["changed"] = sum(
            a["decisions"] != b["decisions"] for a, b in zip(rows, baseline)
        )
        info["lostCalls"] = [
            b["id"]
            for a, b in zip(rows, baseline)
            if not a["decisions"] and b["decisions"]
        ]
    (OUT / (args.stage + ".json")).write_text(
        json.dumps({"summary": info, "rows": rows}, indent=1), encoding="utf-8"
    )
    print(info)
    if info["errors"]:
        raise SystemExit(1)
