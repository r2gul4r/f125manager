import io
import struct
import wave

import pytest

from voice import volume
from voice.radio_cue import RADIO_ACTIVATE_MEDIA, cue_at_volume, load_radio_cue


def chunk(tag, data):
    return tag + struct.pack("<I", len(data)) + data


def test_game_radio_cue_uses_activation_media_and_preserves_pcm(tmp_path):
    pcm = struct.pack("<4h", -300, 400, -500, 600)
    fmt = struct.pack("<HHIIHH", 0xFFFE, 2, 48000, 192000, 4, 16)
    wem = chunk(b"RIFF", b"WAVE" + chunk(b"fmt ", fmt) + chunk(b"data", pcm))
    other = b"unrelated"
    path = tmp_path / "sfx.bnk"
    index = struct.pack(
        "<6I", 29352613, 0, len(other), RADIO_ACTIVATE_MEDIA, len(other), len(wem)
    )
    path.write_bytes(chunk(b"DIDX", index) + chunk(b"DATA", other + wem))
    with wave.open(io.BytesIO(load_radio_cue(path))) as clip:
        assert (clip.getnchannels(), clip.getframerate(), clip.getsampwidth()) == (
            2,
            48000,
            2,
        )
        assert clip.readframes(clip.getnframes()) == pcm
    with wave.open(io.BytesIO(cue_at_volume(load_radio_cue(path), 25))) as reduced:
        assert struct.unpack("<4h", reduced.readframes(2)) == (-75, 100, -125, 150)
    path.write_bytes(chunk(b"DIDX", index[:12]) + chunk(b"DATA", other))
    with pytest.raises(ValueError, match="activation sound missing"):
        load_radio_cue(path)


def test_radio_levels_persist_independently(tmp_path):
    volume.initialize(tmp_path)
    assert volume.levels(tmp_path) == {"voice": 100, "cue": 100}
    volume.set_level(tmp_path, "voice", 30)
    volume.set_level(tmp_path, "cue", 0)
    volume.initialize(tmp_path)
    assert volume.levels(tmp_path) == {"voice": 30, "cue": 0}
    with pytest.raises(ValueError):
        volume.set_level(tmp_path, "voice", 101)
