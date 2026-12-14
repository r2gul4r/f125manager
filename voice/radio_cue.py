"""Read F1 25's play_hud_radio_activate PCM from the user's installed sound bank."""

import io
import os
import struct
import wave
from pathlib import Path

import numpy as np

# metadata.bnk: Event 2362562419 -> Play 653479252 -> Sound 442869184.
RADIO_ACTIVATE_MEDIA = 52913729


def cue_at_volume(cue, percent):
    if percent == 100:
        return cue
    with wave.open(io.BytesIO(cue)) as original:
        pcm = np.frombuffer(original.readframes(original.getnframes()), dtype="<i2")
        buf = io.BytesIO()
        with wave.open(buf, "wb") as reduced:
            reduced.setparams(original.getparams())
            reduced.writeframes(np.rint(pcm * (percent / 100)).astype("<i2").tobytes())
    return buf.getvalue()


def load_radio_cue(bank=None):
    if bank is None:
        steam = (
            Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"))
            / "Steam"
        )
        game = Path(os.environ.get("F125_GAME_DIR", steam / "steamapps/common/F1 25"))
        bank = game / "audio/2025/soundbanks/sfx.bnk"
    with bank.open("rb") as stream:
        entry = None
        while header := stream.read(8):
            kind, size = struct.unpack("<4sI", header)
            if kind == b"DIDX":
                entry = next(
                    (
                        (off, length)
                        for key, off, length in struct.iter_unpack(
                            "<III", stream.read(size)
                        )
                        if key == RADIO_ACTIVATE_MEDIA
                    ),
                    None,
                )
            elif kind == b"DATA" and entry:
                off, length = entry
                if off + length > size:
                    raise ValueError("Invalid radio cue offset")
                stream.seek(off, 1)
                wem = stream.read(length)
                break
            else:
                stream.seek(size, 1)
        else:
            raise ValueError("Game radio activation sound missing")
    if wem[:4] != b"RIFF" or wem[8:12] != b"WAVE":
        raise ValueError("Unknown game radio sound format")
    # Wwise stores 16-bit PCM under an extended fmt tag. Wrap the unmodified
    # samples in a standard PCM header for Windows' PlaySound.
    at, fmt = 12, None
    while at + 8 <= len(wem):
        tag, length = struct.unpack_from("<4sI", wem, at)
        start = at + 8
        if start + length > len(wem):
            break
        if tag == b"fmt ":
            fmt = struct.unpack_from("<HHIIHH", wem, start)
        if tag == b"data" and fmt:
            codec, channels, rate, byte_rate, align, bits = fmt
            if (
                codec not in (1, 0xFFFE)
                or bits != 16
                or align != 2 * channels
                or byte_rate != align * rate
                or not length
                or length % align
            ):
                break
            buf = io.BytesIO()
            with wave.open(buf, "wb") as output:
                output.setparams((channels, 2, rate, 0, "NONE", ""))
                output.writeframes(wem[start : start + length])
            return buf.getvalue()
        at = start + length + (length & 1)
    raise ValueError("Unsupported game radio cue encoding")
