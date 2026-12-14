"""Per-channel radio output levels, shared by the server and local audio worker."""

import sqlite3
from contextlib import closing

CHANNELS = ("voice", "cue")


def initialize(directory):
    with closing(sqlite3.connect(directory / "gp-strategy.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS radio_volume(channel TEXT PRIMARY KEY, percent INTEGER NOT NULL CHECK(percent BETWEEN 0 AND 100))"
        )


def levels(directory):
    with closing(sqlite3.connect(directory / "gp-strategy.sqlite3")) as db:
        return dict.fromkeys(CHANNELS, 100) | dict(
            db.execute("SELECT channel,percent FROM radio_volume")
        )


def set_level(directory, channel, percent):
    if channel not in CHANNELS or type(percent) is not int or not 0 <= percent <= 100:
        raise ValueError("Invalid radio volume")
    with closing(sqlite3.connect(directory / "gp-strategy.sqlite3")) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO radio_volume VALUES(?,?)", (channel, percent)
        )
