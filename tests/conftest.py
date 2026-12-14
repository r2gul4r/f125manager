"""Keep synthetic sessions out of the user’s recording library."""

import pytest


@pytest.fixture(autouse=True)
def recording_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("F125_RECORDING_DIR", str(tmp_path / "recordings"))
    monkeypatch.setenv("F125_PRACTICE_SAVE_DIR", str(tmp_path / "steam-remote"))
    monkeypatch.setenv("F125_VOICE_DIR", str(tmp_path / "voice"))
    # A player's running offline game must not select the integration mode of a test server.
    monkeypatch.setattr("game_strategy_bridge.steam_bridge_owner", lambda: None)
