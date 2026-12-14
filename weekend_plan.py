"""Race planning from this weekend's practice and individual tyre-set observations."""

import json
import sqlite3
from contextlib import closing
from functools import lru_cache
from math import ceil
from pathlib import Path
from time import time_ns

import f125_core
from live_timing import COMPOUNDS
from practice_sim import meeting, player, strategy_profiles
from race_life import fuel_estimate, planned_grid, project


def observation(raw):
    car = player(raw) or {}
    rows = car.get("weekendTyreSets")
    if (
        not rows
        or raw.get("sessionType") not in (*range(1, 18), 19, 20)
        or raw.get("spectating")
        or raw.get("handoff")
    ):
        return None
    return {
        "sets": rows,
        "sessionType": raw["sessionType"],
        "track": raw["track"],
        "length": raw.get("length"),
        "rules": raw.get("strategyRules"),
        "uid": str(raw["uid"]),
        "epoch": raw.get("epoch"),
    }


class WeekendPlans:
    def __init__(self, store):
        self.store = store
        from weekend_chain import WeekendChain

        self.chain = WeekendChain(store.path)
        self.last = None
        self.last_write = None
        self.draft_key = None
        with closing(sqlite3.connect(store.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS weekend_tyres
                          (weekend TEXT PRIMARY KEY, data TEXT NOT NULL)""")

    def observe(self, raw, pit_ms=20000):
        if raw.get("sessionType") not in range(1, 15):
            return
        data = observation(raw)
        if data is None:
            return
        key = meeting(raw)
        revision = (key, data, self.store.revision, pit_ms)
        if key.startswith("session/") or revision == self.draft_key:
            return
        try:
            with closing(sqlite3.connect(self.store.path, timeout=0.1)) as db, db:
                db.execute(
                    "INSERT OR REPLACE INTO weekend_tyres VALUES (?,?)",
                    (key, json.dumps(data)),
                )
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            return  # Next observation retries while practice capture continues.
        self.last_write = (key, data)
        runs = self.store.manual_results(key, time_ns() // 1_000_000)
        if runs:
            self.chain.remember(key, "race", preview_chart(data, runs, pit_ms, None))
        else:
            self.chain.invalidate(key)
        self.draft_key = revision
        self.last = key

    @staticmethod
    @lru_cache(maxsize=8)
    def recorded(db_path, key, run_uid, before_uid):
        """Recover an existing recording made before the grid even on upgrade."""
        root = Path(db_path).parent
        season, _mode, save, event, track = key.split("/")
        gp = f"live/{season}/{track}/{save}/{event}"
        with closing(sqlite3.connect(db_path)) as db:
            uids = {
                uid
                for (uid,) in db.execute(
                    """
                SELECT uid FROM sessions WHERE gp=? AND json_extract(summary,'$.sessionName')
                IN ('Q1','Q2','Q3','Qualifying','One-shot qualifying','Sprint qualifying','SQ1','SQ2','SQ3')
            """,
                    (gp,),
                )
            }
        uids.add(run_uid)
        limits = (
            sorted(root.glob(f"*-{int(before_uid):016x}"))
            if before_uid.isdecimal()
            else []
        )
        paths = sorted(
            (p for u in uids if u.isdecimal() for p in root.glob(f"*-{int(u):016x}")),
            reverse=True,
        )
        for path in paths:
            if limits and path.name >= limits[0].name:
                continue
            try:
                reader = f125_core.Replay(path)
                raw = reader.advance(reader.duration_ms)
                if meeting(raw) == key and (data := observation(raw)):
                    return data
            except (OSError, ValueError):
                continue
        return None

    def preview(
        self,
        raw,
        pit_ms,
        laps=None,
        *,
        key=None,
        detached=False,
        soft_wear=0,
        menu=None,
    ):
        key = key or meeting(raw)
        if detached and (not key or key.startswith("session/")):
            key = self.last
            if not key:
                with closing(sqlite3.connect(self.store.path)) as db:
                    row = db.execute("""SELECT weekend FROM programme_runs WHERE
                        json_extract(data,'$.source')='ddu' AND json_extract(data,'$.invalidatedMs') IS NULL
                        ORDER BY end_ms DESC LIMIT 1""").fetchone()
                key = row[0] if row else None
        if not key or key.startswith("session/"):
            return None
        runs = self.store.manual_results(key, time_ns() // 1_000_000)
        if not runs:
            return None
        self.last = key
        current = observation(raw) if meeting(raw) == key else None
        if not current:
            with closing(sqlite3.connect(self.store.path)) as db:
                row = db.execute(
                    "SELECT data FROM weekend_tyres WHERE weekend=?", (key,)
                ).fetchone()
            current = json.loads(row[0]) if row else None
            if (
                current
                and current["uid"] == str(raw.get("uid"))
                and raw.get("epoch") is not None
                and raw["epoch"] != current["epoch"]
            ):
                current = None
            if not current:
                current = self.recorded(
                    self.store.path,
                    key,
                    str(runs[0]["session"]),
                    str(raw.get("uid", "")),
                )
        chart = preview_chart(current, runs, pit_ms, laps, detached, soft_wear, menu)
        if not detached and not soft_wear and laps is None and menu is None:
            self.chain.remember(key, "race", chart)
        if not detached and menu and not menu.ambiguous and not soft_wear:
            self.chain.remember(
                key,
                menu.kind,
                chart,
                required=menu.required,
                surface=0 if menu.weather < 3 else 1 if menu.weather == 3 else 2,
            )
        chart["preview"]["weekend"] = key
        return chart


def preview_chart(data, runs, pit_ms, laps, detached=False, soft_wear=0, menu=None):
    profiles = strategy_profiles(runs)
    total = laps
    if total is None and data and data["length"]:
        distance = 260000 if data["track"] == 5 else 305000
        total = max(2, min(100, ceil(ceil(distance / data["length"]) / 2)))
    eligible = []
    race = bool(data and data["sessionType"] >= 15)
    for slot, code, wear, available, session in (data or {}).get("sets", ()):
        # FP sets and the dedicated Q3 set can be returned. Only a projection
        # until the race allocation arrives; the recommendation flag is not a rule.
        race_set = session in (15, 16, 17)
        quali_set = session in (5, 6, 8, 9)
        candidate = (
            available
            if race
            else race_set or (quali_set and (available or data["sessionType"] <= 4))
        )
        if wear < 100 and code in (16, 17, 18) and candidate:
            eligible.append(
                {
                    "slot": slot + 1,
                    "tyre": COMPOUNDS[code],
                    "wear": wear,
                    "allocation": "Race" if race or race_set else "Qualifying",
                }
            )
    chart = {
        "onGrid": False,
        "segments": [],
        "total": total,
        **(fuel_estimate(profiles, [0] * total, 0, {}) if total else {"fuel": None}),
        "durationMs": None,
        "gridMessage": "Awaiting tyre allocation and circuit distance",
    }
    if total and eligible:
        codes = {"S": 16, "M": 17, "H": 18}
        soft = min(
            (
                s
                for s in eligible
                if s["tyre"] == "S" and s["allocation"] == "Qualifying"
            ),
            key=lambda s: (s["wear"], s["slot"]),
            default=None,
        )
        sets = [
            (
                codes[s["tyre"]],
                min(100, s["wear"] + (soft_wear if s is soft else 0)),
                True,
                None,
                0,
                False,
            )
            for s in eligible
        ]
        if soft is not None and soft_wear:
            soft["modelWear"] = min(100, soft["wear"] + soft_wear)
        raw = {
            "sessionType": 15,
            "raceKind": "race",
            "totalLaps": total,
            "weather": 0,
            "track": data["track"],
            "strategyRules": data["rules"],
            "weekendPreview": True,
            "player": 0,
            "cars": [{"slot": 0, "lap": 0, "tyreSets": sets}],
        }
        chart = (
            planned_grid(
                {**raw, "weather": menu.weather, "raceKind": menu.kind},
                profiles,
                pit_ms,
                menu,
            )
            if menu
            else project(raw, None, profiles, pit_ms)
        ) or chart
    if (
        total
        and eligible
        and not race
        and not menu
        and soft
        and not soft_wear
        and chart.get("durationMs")
    ):
        reduced = [s for s in eligible if s is not soft]
        alternate = (
            project(
                {
                    **raw,
                    "cars": [
                        {
                            "slot": 0,
                            "lap": 0,
                            "tyreSets": [
                                (codes[s["tyre"]], s["wear"], True, None, 0, False)
                                for s in reduced
                            ],
                        }
                    ],
                },
                None,
                profiles,
                pit_ms,
            )
            if reduced
            else None
        )
        alternative = (alternate or {}).get("durationMs")
        chart["softValue"] = {
            "slot": soft["slot"],
            "withoutMs": alternative,
            "costMs": alternative - chart["durationMs"]
            if alternative is not None
            else None,
        }
    distance_label = (
        "Game distance"
        if menu or (race and laps and not detached)
        else "Planned"
        if laps
        else "50% estimate"
    )
    chart["projectionBasis"] = {
        "distance": distance_label,
        "sets": "Race sets"
        if race and eligible and not detached
        else "Projected sets"
        if eligible
        else "Sets pending",
        "rules": "Rule pending"
        if menu and menu.ambiguous
        else (chart.get("projectionBasis") or {}).get("rules", "Rules assumed"),
    }
    chart["preview"] = {
        "sets": eligible,
        "distance": distance_label,
        "scenario": "Game menu" if menu else "Dry GP",
        "detached": detached,
        "stage": "Race"
        if race
        else "Qualifying"
        if data and data["sessionType"] > 4
        else "Practice",
    }
    return chart
