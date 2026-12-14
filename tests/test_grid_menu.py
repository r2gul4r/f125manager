"""Pre-start menu evidence before a Session packet; run with pytest."""

import asyncio
import socket
from contextlib import closing
from time import monotonic, sleep

import pytest
from PIL import Image, ImageDraw
from test_live_udp import packets

import f125_core
import server
from grid_menu import MenuEvidence, menu_evidence, menu_settings
from race_life import grid_projection


def row(text, x, y, width=40):
    return {"text": text, "x": x, "y": y, "right": x + width, "h": 10}


def test_only_read_laps_from_the_race_summary():
    image = Image.new("RGB", (800, 350))
    rows = [
        row("Alternative strategy", 0, 0),
        row("Pit stops", 8, 100),
        row("Time", 150, 100),
        row("2", 8, 120),
        row("25", 80, 120),
        row("Fuel load", 0, 300),
        row("Tyre life", 280, 30),
        row("Pit lap", 280, 240),
        row("11", 440, 250),
    ]
    assert menu_settings(rows, image) == (25, 0, None)
    assert menu_settings(rows + [row("Sprint", 0, 15)], image) == (25, 0, "sprint")
    assert menu_settings([r for r in rows if r["text"] != "Fuel load"], image) is None
    assert menu_settings(rows + [row("8", 110, 120)], image) is None


def test_game_card_requires_complete_plot_and_unambiguous_mandatory_tyres():
    image = Image.new("RGB", (800, 350))
    draw = ImageDraw.Draw(image)
    rows = [
        row("Alternative strategy", 8, 30),
        row("Tyre life", 280, 30),
        row("Pit stops", 8, 130),
        row("Time", 150, 130),
        row("1", 8, 145),
        row("20", 80, 145),
        row("Pit lap", 280, 240),
        row("0%", 255, 228, 16),
        row("20", 671, 239, 18),
        row("8", 356, 211, 8),
        row("12", 552, 211, 16),
        row("Fuel load", 5, 290),
    ]
    for x, right, fill, line in [
        (280, 440, (64, 53, 4), "yellow"),
        (440, 680, (60, 61, 62), "white"),
    ]:
        draw.polygon([(x, 48), (right, 120), (right, 234), (x, 234)], fill=fill)
        draw.line([(x, 48), (right, 120)], fill=line, width=3)
    offer = ((("M", 8), ("H", 12)),)
    assert menu_evidence(rows, image).offers == offer
    assert (
        menu_evidence(
            rows + [row("Mandatory race tyres: soft and medium", 8, 260)], image
        ).offers
        == offer
    )
    assert (
        menu_evidence(
            rows + [row("Required compounds: both soft and medium", 8, 260)], image
        ).offers
        == ()
    )
    assert (
        menu_evidence(rows + [row("필수 사용 타이어: 하드", 8, 260)], image).offers
        == offer
    )
    assert (
        menu_evidence(rows + [row("Mandatory tyre: soft", 8, 260)], image).offers == ()
    )
    assert (
        menu_evidence(rows + [row("Mandatory tyres: ??", 8, 260)], image).offers == ()
    )
    assert menu_evidence(rows + [row("Invalid strategy", 8, 260)], image).offers == ()
    assert menu_evidence([r for r in rows if r["text"] != "12"], image).offers == ()
    draw.rectangle((440, 45, 680, 234), fill=(60, 61, 62))
    assert menu_evidence(rows, image).offers == ()


def test_grid_uses_distinct_physical_sets_rules_and_observed_wear():
    raw = {
        "totalLaps": 20,
        "weather": 0,
        "sessionType": 16,
        "gridStart": "M",
        "gridTyreSets": [
            (17, 18, False, 10, 0, True),
            (17, 7, False, 14, 0, False),
            (16, 0, True, 10, 0, False),
            (18, 5, True, 15, 0, False),
        ],
    }
    profiles = {0: {"kgPerLap": 1.5, "tyres": {"M": {"paceMs": 92000}}}}
    double = (("M", 4), ("M", 5), ("H", 11))
    soft = (("M", 10), ("S", 10))
    hard = (("M", 9), ("H", 11))
    menu = MenuEvidence(20, 0, "race", (double, soft, hard), (("H",),))

    def run(settings=menu):
        return grid_projection(raw, profiles, 20000, settings)

    segments = run()["segments"]
    assert [(s["tyre"], s["end"], s["points"][0][1]) for s in segments] == [
        ("M", 9, 82),
        ("H", 20, 95),
    ]
    assert not run(menu._replace(offers=(double, soft)))["segments"]
    raw["gridTyreSets"][1] = (17, 7, True, 14, 0, False)
    assert len(run(menu._replace(offers=(double,)))["segments"]) == 3
    assert len(run()["segments"]) == 2
    for settings in [
        None,
        menu._replace(laps=9),
        menu._replace(kind="sprint"),
        menu._replace(offers=()),
    ]:
        chart = run(settings)
        assert (
            chart["segments"] == []
            and chart["gridMessage"]
            and chart["fuel"]["kg"] == 31.5
        )
    raw.pop("gridTyreSets")
    assert "inventory" in run()["gridMessage"]


@pytest.mark.parametrize("year", [2025, 2026])
def test_grid_inventory_precedes_timing_and_never_uses_rivals(year):
    session = packets(year)[1]
    allocation = bytearray(231)
    allocation[:29] = session[:29]
    allocation[6] = 12
    allocation[30:37] = bytes((18, 17, 13, 1, 4, 24, 17))
    allocation[230] = 0
    with (
        closing(f125_core.UdpReceiver("127.0.0.1", 0)) as rx,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx,
    ):
        count = 0

        def send(data):
            nonlocal count
            count += 1
            tx.sendto(data, ("127.0.0.1", rx.port))
            until = monotonic() + 2
            while monotonic() < until:
                snap = rx.snapshot()
                if snap["accepted"] >= count:
                    return snap
                sleep(0.005)
            pytest.fail("UDP receiver did not accept the test packet")

        assert "gridTyreSets" not in send(allocation)
        allocation[29] = session[27]
        expected = [(17, 13, True, 17, 0, True)]
        assert send(allocation)["gridTyreSets"] == expected
        assert send(session)["gridTyreSets"] == expected
        session[35] = 1
        session[23] += 1
        assert "gridTyreSets" not in send(session)
        wire = packets(year)
        send(wire[4])
        snapshot = send(wire[2])
        car = next(c for c in snapshot["cars"] if c["slot"] == snapshot["player"])
        assert car["weekendTyreSets"] == [(0, 17, 13, True, 4)]


def test_event_only_menu_yields_to_lights_out(monkeypatch):
    event_only = {
        "uid": "123",
        "epoch": 1,
        "ageMs": None,
        "accepted": 3,
        "gridTyreSets": [(17, 10, True, 20, 0, True), (18, 2, True, 20, 0, False)],
    }
    driving = {
        **event_only,
        "sessionType": 15,
        "ageMs": 0,
        "player": 0,
        "cars": [{"slot": 0, "lap": 1, "speed": 60}],
        "events": [(8, "LGOT", 255, 1, [])],
    }
    monkeypatch.setattr(server.app.state, "grid_lock", asyncio.Lock(), raising=False)
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    state = server.app.state
    for key, value in {
        "grid_menu": SimpleNamespace(
            read=lambda session: MenuEvidence(
                26, 0, "race", ((("M", 12), ("H", 14)),), ()
            )
        ),
        "grid_advisor": SimpleNamespace(
            prepare=AsyncMock(), profiles={}, grid_kind="race"
        ),
        "advisor": SimpleNamespace(
            programmes=SimpleNamespace(indexed_race_weekend=lambda uid, laps: None)
        ),
        "record_dir": ".",
        "pit_ms": 20000,
        "radio_snapshot": None,
    }.items():
        monkeypatch.setattr(state, key, value, raising=False)
    monkeypatch.setattr(server, "native_snapshot", lambda: event_only)
    view = asyncio.run(server.ddu_tyre_life())
    assert (
        view["source"] == "menu"
        and view["phase"] == "grid"
        and len(view["chart"]["segments"]) >= 2
    )
    grid = {
        **driving,
        "totalLaps": 26,
        "weather": 0,
        "events": [],
        "cars": [{"slot": 0, "lap": 0, "tyreSets": list(event_only["gridTyreSets"])}],
    }
    monkeypatch.setattr(server, "native_snapshot", lambda: grid)
    forecast = asyncio.run(server.ddu_tyre_life())["chart"]
    assert forecast["planSource"] == "App projection"
    assert [(s["tyre"],s["end"]) for s in forecast["segments"]] == [("M",11),("H",26)]
    with monkeypatch.context() as patch:
        patch.setattr(state.grid_menu, "read", lambda _: None)
        assert asyncio.run(server.ddu_tyre_life())["chart"]["segments"] == forecast["segments"]
    # Menu inspection can finish after lights out.
    snapshots = iter([event_only, driving])
    monkeypatch.setattr(server, "native_snapshot", lambda: next(snapshots))
    assert asyncio.run(server.ddu_tyre_life())["chart"] is None
    car = driving["cars"][0]
    car.update(result=2, lap=7, compound=17, age=3, stints=[(4, 16), (255, 17)])
    driving.update(totalLaps=26, weather=0)
    frame = {
        "mode": "race",
        "isRace": True,
        "acceptedStops": [{"lap": 12, "tyre": "H"}],
        "planRevision": 17,
    }
    state.advisor.revision = 17
    state.radio_snapshot = (server.radio_context(driving), server.monotonic(), frame)
    monkeypatch.setattr(server, "native_snapshot", lambda: driving)
    view = asyncio.run(server.ddu_tyre_life())
    assert view["phase"] == "race" and view["chart"]["history"] == [
        {"tyre": "S", "start": 1, "end": 4}
    ]
    assert view["chart"]["segments"][0]["end"] == 12
    frame["acceptedStops"] = []
    assert len(asyncio.run(server.ddu_tyre_life())["chart"]["segments"]) == 1
    del frame["acceptedStops"]
    carried = asyncio.run(server.ddu_tyre_life())["chart"]
    assert carried["carried"] and carried["revision"] == 17
    state.advisor.revision = frame["planRevision"] = 18
    assert asyncio.run(server.ddu_tyre_life())["chart"] is None
    state.advisor.revision = frame["planRevision"] = 17
    car["pitStops"] = 1
    state.radio_snapshot = (server.radio_context(driving), server.monotonic(), frame)
    assert asyncio.run(server.ddu_tyre_life())["chart"] is None
