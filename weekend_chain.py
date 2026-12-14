"""Handoff from planning to live decisions. Never apply a what-if scenario."""

import json
import sqlite3
from contextlib import closing

from live_timing import current_tyre, fitted_set, race_kind
from practice_sim import meeting, player
from race_life import fits, planned_grid


def schedule(chart):
    parts = (chart or {}).get("segments", ())
    if not parts:
        return None
    return {
        "total": chart["total"],
        "start": parts[0]["tyre"],
        "stops": [{"lap": s["start"], "tyre": s["tyre"]} for s in parts[1:]],
    }


class WeekendChain:
    def __init__(self, path):
        self.path = path
        self.last = None
        self.menu_rules = None
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS weekend_strategy(
              meeting TEXT, kind TEXT, plan TEXT NOT NULL, PRIMARY KEY(meeting,kind))""")

    def observe_menu(self, uid, menu):
        # A menu can arrive before either the inventory or the meeting identity.
        if uid and str(uid) != "0" and menu and menu.required and not menu.ambiguous:
            self.menu_rules = (str(uid), menu.kind, menu.laps, menu.required)

    def requirements(self, raw):
        if self.menu_rules:
            uid, kind, laps, rules = self.menu_rules
            if (
                uid == str(raw.get("uid"))
                and laps == raw.get("totalLaps")
                and (not kind or kind == race_kind(raw))
            ):
                return rules
        return ()

    def remember(self, key, kind, chart, *, uid=None, required=(), surface=0):
        if (
            not key
            or key.startswith("session/")
            or not kind
            or not (plan := schedule(chart))
        ):
            return
        payload = json.dumps(
            dict(
                plan, uid=str(uid) if uid else None, required=required, surface=surface
            )
        )
        if self.last == (key, kind, payload):
            return
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO weekend_strategy VALUES(?,?,?)",
                (key, kind, payload),
            )
        self.last = (key, kind, payload)

    def invalidate(self, key):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM weekend_strategy WHERE meeting=?", (key,))
        self.last = None

    def read(self, raw):
        kind = race_kind(raw)
        key = meeting(raw)
        if key.startswith("session/") or not kind:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT plan FROM weekend_strategy WHERE meeting=? AND kind=?",
                (key, kind),
            ).fetchone()
        if row:
            plan = json.loads(row[0])
            if plan["total"] == raw["totalLaps"] and plan["uid"] in (
                None,
                str(raw["uid"]),
            ):
                return plan
        return None


def opening(raw, profiles, pit_ms, prior):
    """Use only the actual allocation, and only before the first service."""
    car = player(raw)
    if (
        not car
        or car["lap"] > 1
        or car["pitStops"]
        or not fitted_set(car)
        or car.get("pit")
        or not race_kind(raw)
        or raw.get("weather") not in range(6)
        or raw.get("safety") in (1, 2)
        or car.get("flag") == 4
    ):
        return None
    tyre = current_tyre(car)[0]
    if not tyre:
        return None
    grid = {
        **raw,
        "gridStart": tyre,
        "requiredTyres": raw.get("requiredTyres") or (prior or {}).get("required", ()),
    }
    chart = planned_grid(grid, profiles, pit_ms, prior=prior)
    if chart and fits(chart, car):
        return schedule(chart) | {
            "source": "weekend" if chart.get("retained") else "allocation"
        }
