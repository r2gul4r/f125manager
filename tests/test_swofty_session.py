import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import server
from demo_strategy import Plan
from game_mfd import RacePitSync
from game_strategy_bridge import NativeStrategyQueue, StrategyModes
from swofty_session import marker_owner, process_identity


def test_automatic_switch_cancels_inflight_keys_and_old_native_receipts(tmp_path):
    owner = None
    state = SimpleNamespace()
    raw = {"uid":"123", "epoch":3, "player":0, "ageMs":0, "totalLaps":29,
           "cars":[{"slot":0, "result":2, "pit":False, "pitStops":0, "lap":5}]}
    modes = StrategyModes("auto", tmp_path, lambda: raw, lambda path: owner)
    frame = {"isRace":True, "mode":"race", "lap":5, "totalLaps":29, "selectedPlan":"C"}
    plan = Plan("S", ((8,"M"), (18,"H")))

    async def exercise():
        nonlocal owner
        modes.refresh(state, force=True)
        vanilla = state.game_sync
        started, released = asyncio.Event(), asyncio.Event()
        checks = []
        async def key(tyre, valid):
            checks.append(valid)
            assert valid()
            started.set()
            try:
                await asyncio.Future()
            finally:
                released.set()
        vanilla.send = key
        vanilla.submit(raw, frame, plan)
        await asyncio.wait_for(started.wait(), 1)
        owner = (731, 9999, "swofty-ko.exe")
        assert not checks[0]()
        modes.refresh(state, force=True)
        await asyncio.wait_for(released.wait(), 1)
        native = state.game_sync
        assert isinstance(native, NativeStrategyQueue)
        native.submit(raw, frame, plan)
        old_id = native.offer.id
        modes.refresh(state, force=True)
        assert state.game_sync is native and native.status == "WAITING"
        owner = None
        modes.refresh(state, force=True)
        assert isinstance(state.game_sync, RacePitSync)
        assert state.game_sync.pending is None and native.status == "EXPIRED"
        owner = (731, 10000, "swofty-ko.exe")
        modes.refresh(state, force=True)
        assert isinstance(state.game_sync, NativeStrategyQueue)
        assert state.game_sync.offer is None
        with pytest.raises(ValueError, match="Superseded"):
            state.game_sync.receipt(raw, old_id, "CLAIMED", 0, 5, 29)
    asyncio.run(exercise())


def test_fixed_settings_override_the_launcher(tmp_path):
    for setting, expected in [("swofty", NativeStrategyQueue), ("mfd", RacePitSync)]:
        state = SimpleNamespace()
        modes = StrategyModes(setting, tmp_path, dict, lambda path: pytest.fail("Unexpected marker lookup"))
        modes.refresh(state, force=True)
        assert isinstance(state.game_sync, expected)


def test_marker_requires_pid_start_time_and_absolute_image(tmp_path):
    path = tmp_path / "marker.json"
    exe = str(tmp_path / "swofty-ko.exe")
    marker = {"version":1, "pid":731, "startFileTime":"10000", "exe":exe}
    path.write_text(json.dumps(marker), encoding="utf-8-sig")
    assert marker_owner(path, lambda pid: (10000, exe)) == (731, 10000, os.path.normcase(exe))
    for identity in [(10001, exe), (10000, str(tmp_path / "different" / "swofty-ko.exe")), None]:
        assert marker_owner(path, lambda pid, expected=identity: expected) is None
    for key, val in [("pid",0),("exe","swofty-ko.exe"),("exe",str(tmp_path/"other.exe")),("startFileTime",1.2)]:
        path.write_text(json.dumps({**marker,key:val}))
        assert marker_owner(path, lambda pid, expected=val: (10000, str(expected))) is None


@pytest.mark.skipif(os.name != "nt", reason="Win32 process identity and PowerShell FILETIME")
def test_real_marker_switches_running_server_and_preserves_its_udp_receiver(tmp_path, monkeypatch):
    exe = tmp_path / "swofty-ko.exe"
    shutil.copyfile(Path(os.environ["WINDIR"]) / "System32/ping.exe", exe)
    monkeypatch.delenv("F125_GAME_STRATEGY_MODE", raising=False)
    monkeypatch.delenv("F125_HANDOFF_RECORDING", raising=False)
    monkeypatch.setenv("F125_UDP_PORT", "0")
    monkeypatch.setenv("F125_RECORDING_DIR", str(tmp_path / "captures"))
    monkeypatch.setenv("F125_RADIO_SESSION_DIR", str(tmp_path / "radio"))
    with TestClient(server.app, client=("127.0.0.1",41000)) as client:
        url = "/api/strategy-bridge/status"
        info = client.get(url).json()
        assert info["mode"] == "mfd" and info["capability"] == "swofty-auto-v1"
        receiver = server.app.state.udp
        marker = Path(info["markerPath"])
        proc = subprocess.Popen([str(exe), "-n", "30", "127.0.0.1"], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            stamp = subprocess.check_output(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-Process -Id {proc.pid}).StartTime.ToUniversalTime().ToFileTimeUtc().ToString()"],
                text=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=10,
            ).strip()
            assert process_identity(proc.pid)[0] == int(stamp)
            marker.write_text(json.dumps({"version":1,"pid":proc.pid,"startFileTime":stamp,"exe":str(exe)}))
            assert client.get(url).json()["mode"] == "swofty"
        finally:
            proc.terminate()
            proc.wait(timeout=5)
        assert marker.exists() and marker_owner(marker) is None
        assert client.get(url).json()["mode"] == "mfd"
        assert server.app.state.udp is receiver
