import asyncio
import os
import socket
import sqlite3
import struct
from contextlib import closing
from time import monotonic, sleep, time_ns

import pytest
from PIL import Image, ImageDraw, ImageFont
from test_live_udp import packets

import f125_core
from practice_programmes import (
    PracticeMonitor,
    read_page,
    recognise,
    season_key,
    weekend_key,
)
from race_strategy import AdvisorView, RacePlanStore


def test_unarmed_screen_result_is_not_live_race_evidence(tmp_path):
    service = RacePlanStore(tmp_path)
    monitor = PracticeMonitor(service.programmes)
    practice = raw()
    drive(monitor, practice)

    def result():
        return "result", "race", ("1.85 kg", 1.85), ("1.20", 1.2)

    monitor.observe(practice, result)
    monitor.observe(practice, result)
    wire = packets(2026, uid=99)
    wire[1][36] = practice["track"]
    wire[1][694] = 79
    struct.pack_into("<II", wire[1], 670, 2, 3)
    with (
        closing(f125_core.UdpReceiver("127.0.0.1", 0)) as receiver,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender,
    ):
        for packet in wire.values():
            sender.sendto(packet, ("127.0.0.1", receiver.port))
        end = monotonic() + 3
        while monotonic() < end:
            state = receiver.snapshot()
            if state.get("cars") and state["accepted"] >= len(wire):
                break
            sleep(0.01)
    me = next(c for c in state["cars"] if c["slot"] == state["player"])
    me["tyreSets"] = [(17, 0, True, 24, 0, True), (18, 0, True, 48, 0, False)]
    view = AdvisorView(service, directions=True)
    asyncio.run(view.prepare(state, tmp_path, time_ns() // 1_000_000))
    frame = view.render(state)
    assert "programmeResult" not in frame and "practiceRaceFuelKg" not in frame
    assert "practiceAdjustedLife" not in frame
    assert frame["forecast"] and me["tyreSets"][0][3] == 24
    me.update(wheelWear=[40] * 4, completedWear=[[2] * 4] * 3)
    assert "practiceAdjustedLife" not in view.render(state)
    assert "programmeResult" not in view.render(dict(state, weather=5))


def raw(**changes):
    return dict(
        {
            "format": 2026,
            "strategyRules": (13, 79),
            "track": 17,
            "seasonLink": 2,
            "weekendLink": 3,
            "uid": "42",
            "epoch": 1,
            "sessionType": 2,
            "player": 0,
            "weather": 0,
            "timingFrame": 100,
            "cars": [
                {"slot": 0, "driverStatus": 0, "lap": 1, "compound": 17, "pit": True}
            ],
        },
        **changes,
    )


def rows(*lines):
    return [
        {"text": text, "x": 10, "right": 310, "y": i * 60, "h": 20}
        for i, text in enumerate(lines)
    ]


def test_menu_ambiguity_units_and_partial_numbers():
    assert (
        read_page(rows("Practice Programmes", "Race Strategy", "Qualifying Pace"))[0]
        == "unknown"
    )
    selected = rows("Practice Programmes", "Race Strategy", "Qualifying Pace")
    selected[2]["highlighted"] = True
    assert read_page(selected)[:2] == ("selection", "qualifying")
    page = read_page(
        rows(
            "레이스 전략 결과", "평균 연료 소모량 1,850 kg/랩", "타이어 마모 계수 110%"
        )
    )
    assert page == ("result", "race", ("1,850 kg/랩", 1.85), ("110%", 1.1))
    page = read_page(rows("Tyre Wear Factor 1 10", "Average Fuel Burn 1.85 lb"))
    assert page[2:] == (None, None)


def drive(monitor, state, programme="race"):
    monitor.observe(state, lambda: ("selection", programme, None, None))
    car = state["cars"][0]
    for lap in (2, 3, 4):
        monitor.observe(
            dict(state, cars=[dict(car, driverStatus=1, pit=False, lap=lap)]),
            lambda: pytest.fail("on-track screen OCR"),
        )


def test_result_is_scoped_repeatable_and_flashback_safe(tmp_path):
    service = RacePlanStore(tmp_path)
    db = service.programmes
    monitor = PracticeMonitor(db)
    state = raw()
    completed = lambda: ("result", "race", ("1.85 kg", 1.85), ("1.10", 1.1))
    drive(monitor, state)
    monitor.observe(state, completed)
    assert not db.results(weekend_key(state), 2**62)
    monitor.observe(state, completed)
    monitor.observe(state, completed)
    (saved,) = db.results(weekend_key(state), 2**62)
    assert (saved["firstLap"], saved["lastLap"], saved["wearText"]) == (2, 4, "1.10")
    assert not db.results(weekend_key(raw(seasonLink=4)), 2**62)
    assert not db.results(weekend_key(raw(weekendLink=4)), 2**62)
    assert not db.results(weekend_key(state), 0)
    race = raw(uid="43", sessionType=15)
    view = AdvisorView(service, directions=True)
    asyncio.run(view.prepare(race, tmp_path, time_ns() // 1_000_000))
    assert view.results == []
    monitor.observe(dict(state, epoch=2, rewindLimits=[(0, 10)]), completed)
    assert not db.results(weekend_key(state), 2**62)
    drive(monitor, state, "qualifying")
    monitor.observe(state, completed)
    monitor.observe(state, completed)
    assert not db.results(weekend_key(state), 2**62)


def test_career_link_only_groups_archive_not_programme_results(tmp_path):
    service = RacePlanStore(tmp_path)
    store = service.programmes
    for season, uid, save in [(2, "a", "Alpha"), (3, "b", "Beta"), (4, "c", "Alpha")]:
        state = raw(uid=uid, seasonLink=season)
        store.bind(season_key(state), save)
        with closing(sqlite3.connect(store.path)) as con, con:
            store.index_session(con, state, uid)
            con.execute("INSERT INTO sessions VALUES(?,?,?)", (uid, uid, "{}"))
    assert [r["uid"] for r in store.archive(season_key(raw()))] == ["c", "a"]
    assert [r["uid"] for r in store.archive(season_key(raw(seasonLink=3)))] == ["b"]
    assert season_key(raw(seasonLink=0)) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows system OCR")
@pytest.mark.parametrize("korean", [True, False])
def test_os_ocr_programme_results(korean):
    image = Image.new("RGB", (1400, 420), "#131313")
    draw = ImageDraw.Draw(image)
    labels = (
        ["레이스 전략 프로그램 결과", "평균 연료 소모량", "타이어 마모 계수"]
        if korean
        else ["Race Strategy - Completed", "Average Fuel Burn", "Tyre Wear Factor"]
    )
    for n, (label, value) in enumerate(
        zip(labels, ["", "1.85 kg", "1.10"], strict=True)
    ):
        for x, text, font in [(40, label, "malgun.ttf"), (580, value, "arial.ttf")]:
            draw.text(
                (x, 20 + 100 * n),
                text,
                font=ImageFont.truetype("C:/Windows/Fonts/" + font, 42),
                fill="white",
            )
    assert recognise(image) == ("result", "race", ("1.85 kg", 1.85), ("1.10", 1.1))
