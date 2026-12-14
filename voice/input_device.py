"""Windows capture endpoint selection shared with the local radio worker."""

import sqlite3
import subprocess
from contextlib import closing


def initialize(directory):
    with closing(sqlite3.connect(directory / "gp-strategy.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS radio_input(singleton INTEGER PRIMARY KEY CHECK(singleton=1), device TEXT, label TEXT)")


def selected(directory):
    with closing(sqlite3.connect(directory / "gp-strategy.sqlite3")) as db:
        row = db.execute("SELECT device,label FROM radio_input WHERE singleton=1").fetchone()
    return {"id":row[0], "label":row[1]} if row else {"id":"", "label":"Windows default"}


def devices(runtime):
    result = subprocess.run(
        [runtime / "vk3/voice-endpoint-v2.exe", "list-inputs"],
        capture_output=True, encoding="utf-8-sig", timeout=4, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    options = []
    for line in result.stdout.splitlines():
        device, separator, label = line.partition("\t")
        if separator and device:
            options.append({"id":device, "label":label})
    return options


def choose(directory, runtime, device):
    label = "Windows default"
    if device:
        label = next((d["label"] for d in devices(runtime) if d["id"] == device), None)
        if label is None:
            raise ValueError("입력 장치가 연결 해제됐어. 목록을 새로고침해.")
    with closing(sqlite3.connect(directory / "gp-strategy.sqlite3")) as db, db:
        db.execute("INSERT OR REPLACE INTO radio_input VALUES(1,?,?)", (device, label))
    return {"id":device, "label":label}
