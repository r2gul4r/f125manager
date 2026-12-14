import io
import json
import socket
import struct
import wave
from queue import Empty, Queue
from threading import Event

import pytest
from fastapi.testclient import TestClient
from test_live_udp import packets

from server import app
from voice import volume
from voice.strategy_radio import (
    PIT_REFERENCE,
    PLAN_SWITCHES,
    BonoReference,
    StrategyRadio,
    message_clips,
    race_call,
    strategy_message,
)
from voice.traffic_audio import clip_id


@pytest.mark.parametrize("switch", PLAN_SWITCHES.values())
def test_switch_audio_pauses_before_the_pit_instruction(tmp_path, switch):
    line = f"Our plan has changed. {switch} Box next lap for hard tyres."
    tone = b"\xe8\x03" * 240
    radio = StrategyRadio(tmp_path)
    radio.reference = BonoReference(tmp_path, ())
    try:
        for part in message_clips(line):
            with wave.open(str(tmp_path / (clip_id(part) + ".wav")), "wb") as wav:
                wav.setparams((1, 2, 24000, 0, "NONE", ""))
                wav.writeframes(tone)
        with wave.open(io.BytesIO(radio._clip(line))) as wav:
            pcm = wav.readframes(wav.getnframes())
        assert pcm == tone * 3 + bytes(10800 * 2) + tone
        with wave.open(io.BytesIO(radio._clip(switch))) as wav:
            assert wav.readframes(wav.getnframes()) == tone * 2
    finally:
        radio.close()


def test_clean_reference_pairs_pcm_with_transcript_and_isolates_old_clips(tmp_path):
    training = tmp_path / "training"
    runtime = tmp_path / "runtime"
    source = training / PIT_REFERENCE
    source.parent.mkdir(parents=True)
    pcm = b"\x18\x00" * 2400
    with wave.open(str(source), "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", ""))
        stream.writeframes(pcm)
    record = {"wav": PIT_REFERENCE, "speaker": "bono", "text": "Pit window."}
    manifest = training / "manifest.json"
    manifest.write_text(json.dumps([record]))
    first = BonoReference.load(runtime, training)
    assert first.folder != runtime / "bono/quick"
    assert (runtime / first.command[3]).read_bytes() == pcm
    assert (
        first.command[4] == record["text"]
        and runtime / first.command[5] == first.folder
    )
    assert BonoReference.load(runtime, training) == first
    manifest.write_text(json.dumps([{**record, "text": "Box this lap."}]))
    assert BonoReference.load(runtime, training).folder != first.folder
    with wave.open(str(source), "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", ""))
        stream.writeframes(pcm * 2)
    manifest.write_text(json.dumps([record]))
    assert BonoReference.load(runtime, training).folder != first.folder


def racing(**updates):
    return {
        "session": "123/1",
        "mode": "race",
        "lap": 10,
        "isRace": True,
        "player": 0,
        "cars": [{"tyre": "M"}],
        "forecast": {
            "recommended": "B",
            "plans": [{"id": "B", "stops": [{"lap": 12, "tyre": "I"}]}],
        },
        **updates,
    }


def test_accepted_and_proposed_radio_use_the_next_actionable_stop():
    accepted = [{"lap": 15, "tyre": "H"}, {"lap": 24, "tyre": "S"}]
    assert strategy_message(racing(acceptedStops=accepted)) is None
    assert strategy_message(racing(lap=12, acceptedStops=accepted)) == (
        "123/1",
        12,
        "Box on lap 15 for hard tyres.",
    )
    attack = strategy_message(racing(acceptedStops=accepted, holdingPlan=False))
    assert message_clips(attack[2]) == [
        "Recommendation.",
        "Box on lap 12.",
        "Intermediate tyres.",
    ]
    assert (
        strategy_message(racing(acceptedStops=accepted, lap=15))[2]
        == "Box this lap for hard tyres."
    )
    assert (
        strategy_message(racing(acceptedStops=[], forecast=None))[2]
        == "Stay out to the flag on the medium tyres."
    )
    assert strategy_message(racing(forecast=None))[2] == "Waiting for a pit strategy."
    assert (
        strategy_message(
            racing(
                forecast={
                    "recommended": "B",
                    "plans": [{"id": "B", "codexExpired": True, "stops": []}],
                }
            )
        )[2]
        == "Waiting for a pit strategy."
    )


@pytest.mark.parametrize(
    "updates",
    [
        {"paused": True},
        {"raceFinished": True},
        {"flag": "RED"},
        {"isRace": False},
        {"mode": "grid"},
        {"player": -1},
        {"cars": [{"pit": True}]},
        {"raceAdvice": {"serve_penalty": True}},
    ],
)
def test_silent_race_states(updates):
    assert strategy_message(racing(**updates)) is None


def directed(lap, direction="A", stops=((15, "H"),), remaining=None, total_laps=20, **updates):
    wire = [{"lap": at, "tyre": tyre} for at, tyre in stops]
    return racing(
        lap=lap,
        totalLaps=total_laps,
        directionMode=True,
        activeDirection=direction,
        plan={"start": "M", "stops": wire},
        acceptedStops=wire if remaining is None else remaining,
        forecast={"recommended": "A", "plans": [{"id": "A", "stops": wire}]},
        **updates,
    )


def test_bono_from_offer_to_chequered_flag():
    heard = race_call(directed(10, None))
    assert heard.message() == (
        "123",
        0,
        "We're going for the overcut. Stay out.",
    )
    assert race_call(directed(10)).message(heard) is None
    assert race_call(directed(11)).message(heard) is None
    for lap, instruction in (
        (12, "Box on lap 15 for hard tyres."),
        (13, "Box on lap 15 for hard tyres."),
        (14, "Box next lap for hard tyres."),
        (15, "Box this lap for hard tyres."),
    ):
        now = race_call(directed(lap))
        assert now.message(heard) == ("123/1", lap, instruction)
        assert now.message(now) is None
        heard = now
    served = race_call(directed(16, remaining=[], cars=[{"tyre": "H"}]))
    assert served.message(heard)[2] == "Stay out to the flag on the hard tyres."
    final = race_call(directed(20, remaining=[], cars=[{"tyre": "H"}]))
    assert (
        final.message(served)[2] == "Final lap. Stay out to the flag on the hard tyres."
    )
    assert final.message(final) is None
    assert race_call(directed(20, raceFinished=True)) is None


def test_schedule_revision_and_direction_switch_call_only_committed_changes():
    old = race_call(directed(10))
    revised = race_call(directed(10, stops=((16, "I"),)))
    assert (
        revised.message(old)[2]
        == "Our plan has changed. Box on lap 16 for intermediate tyres."
    )
    assert revised.message(revised) is None
    for direction, tactic in (
        ("B", "undercut"),
        ("C", "contingency strategy"),
        ("A", "overcut"),
    ):
        now = race_call(directed(15, direction, ((16, "I"),)))
        assert now.message(revised)[2] == (
            f"Our plan has changed. Plan {direction}, Plan {direction}. "
            f"Let's switch to the {tactic}. Box next lap for intermediate tyres."
        )
        assert now.message(now) is None
        revised = now
    two = race_call(directed(15, stops=((16, "I"), (19, "S"))))
    assert two.message(revised)[2].endswith("Box on lap 19 for soft tyres.")
    assert revised.message(two)[2].endswith("No more stops after that.")


def test_automatic_countdown_restarts_for_next_stop_without_repeating_the_plan():
    stops = ((15, "H"), (24, "S"))
    def call(lap, **kwargs):
        return race_call(directed(lap, stops=stops, automaticStrategy=True, total_laps=30, **kwargs))
    first = call(8)
    assert "Box" not in first.message()[2]
    assert call(11).message(first) is None
    pit = call(15)
    assert pit.message(first)[2] == "Box this lap for hard tyres."
    after = [{"lap": 24, "tyre": "S"}]
    assert call(16, remaining=after).message(pit) is None
    assert call(20, remaining=after).message(pit) is None
    assert call(21, remaining=after).message(pit)[2] == "Box on lap 24 for soft tyres."


def test_final_lap_and_immediate_pit_at_recommendation():
    assert (
        race_call(directed(14, None)).message()[2].endswith("Stay out. Box next lap.")
    )
    assert (
        race_call(directed(15, None))
        .message()[2]
        .endswith("Box this lap for hard tyres.")
    )
    assert race_call(directed(20, None)).message()[2] == "Final lap."
    assert (
        race_call(directed(20, stops=((20, "I"),))).message()[2]
        == "Final lap. Box this lap for intermediate tyres."
    )
    assert race_call(directed(20, cars=[{"pit": True}])).message()[2] == "Final lap."
    assert message_clips("Final lap. Box this lap for intermediate tyres.") == [
        "Final lap.",
        "Box this lap for intermediate tyres.",
    ]


def test_pending_call_is_replaced_before_playback(tmp_path, monkeypatch):
    volume.initialize(tmp_path)
    volume.set_level(tmp_path, "voice", 39)
    rendering, release = Event(), Event()
    played = Queue()
    radio = StrategyRadio(tmp_path)

    def render(line):
        rendering.set()
        assert release.wait(5)
        return line

    monkeypatch.setattr(radio, "_clip", render)
    monkeypatch.setattr(radio, "_play", lambda clip, gain: played.put((clip, gain)))
    try:
        radio.update(("123/0", 6, "Old schedule"))
        assert rendering.wait(5)
        radio.update(("123/0", 6, "New schedule"))
        release.set()
        assert played.get(timeout=5) == ("New schedule", 39)
        radio.update(None)
        radio.update(("123/0", 6, "New schedule"))
        radio.update(("123/0", 7, "New schedule"))
        assert played.get(timeout=5) == ("New schedule", 39)
        assert played.empty()
    finally:
        release.set()
        radio.close()


def test_worker_tracks_the_delivered_direction_when_a_plan_changes_during_audio(
    tmp_path, monkeypatch
):
    volume.initialize(tmp_path)
    playing, release = Event(), Event()
    played = Queue()
    radio = StrategyRadio(tmp_path)
    monkeypatch.setattr(radio, "_clip", lambda line: line)

    def playback(line, gain):
        played.put(line)
        if line.startswith("We're"):
            playing.set()
            assert release.wait(5)

    monkeypatch.setattr(radio, "_play", playback)
    try:
        radio.observe(directed(10, None))
        assert playing.wait(5)
        radio.observe(directed(10, "B", ((11, "S"),)))
        release.set()
        assert played.get(timeout=2).endswith("Stay out.")
        switched = played.get(timeout=4)
        assert (
            switched
            == "Our plan has changed. Plan B, Plan B. Let's switch to the undercut. Box next lap for soft tyres."
        )
        for _ in range(3):
            radio.observe(directed(10, "B", ((11, "S"),)))
        with pytest.raises(Empty):
            played.get(timeout=0.8)
        radio.observe(directed(11, "B", ((11, "S"),)))
        assert played.get(timeout=4) == "Box this lap for soft tyres."
    finally:
        release.set()
        radio.close()


def test_live_udp_announces_without_dashboard_then_across_two_clients(monkeypatch):
    monkeypatch.setenv("F125_UDP_PORT", "0")
    monkeypatch.delenv("F125_HANDOFF_RECORDING", raising=False)
    played = Queue()
    monkeypatch.setattr(StrategyRadio, "_clip", lambda self, line: line)
    monkeypatch.setattr(
        StrategyRadio, "_play", staticmethod(lambda line, gain: played.put(line))
    )
    with (
        TestClient(app) as client,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender,
    ):
        addr = ("127.0.0.1", app.state.udp.port)
        wire = packets(2026)
        wire[1][32] = 24
        sets = bytearray(231)
        sets[:29] = wire[1][:29]
        sets[6], sets[29] = 12, 1
        for i, (code, life) in enumerate(((17, 9), (18, 20), (16, 7))):
            struct.pack_into(
                "<BBBBBBBhB",
                sets,
                30 + 10 * i,
                code,
                code,
                5,
                1,
                15,
                life,
                15,
                100,
                i == 0,
            )
        for packet in [*wire.values(), sets]:
            sender.sendto(packet, addr)
        first = played.get(timeout=6)
        with (
            client.websocket_connect("/ws/live") as one,
            client.websocket_connect("/ws/live") as two,
        ):
            frame = one.receive_json()["frame"]
            assert frame["automaticStrategy"] and frame["activeDirection"]
            assert frame["plan"]["start"] == "M"
            assert frame["acceptedStops"][0]["lap"] >= frame["lap"] + 3
            assert first == strategy_message(frame)[2]
            assert two.receive_json()["frame"]["plan"] == frame["plan"]
            wire = packets(2026, frame=11)
            for slot in (0, 1):
                wire[2][29 + 57 * slot + 33] = max(frame["lap"] + 1, frame["acceptedStops"][0]["lap"] - 3)
            sender.sendto(wire[2], addr)
            assert played.get(timeout=4).startswith("Box ")
            with pytest.raises(Empty):
                played.get(timeout=0.8)
