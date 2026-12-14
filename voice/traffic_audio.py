"""Pre-render short traffic radio phrases, then assemble the current live gap."""

import hashlib
import io
import re
import subprocess
import sys
import wave
from functools import lru_cache
from pathlib import Path

import numpy as np

NAMES = ("Albon", "Alonso", "Antonelli", "Bearman", "Bortoleto", "Bottas", "Colapinto", "Doohan",
         "Gasly", "Hadjar", "Hamilton", "Hulkenberg", "Hülkenberg", "Lawson", "Leclerc", "Lindblad",
         "Magnussen", "Norris", "Ocon", "Perez", "Piastri", "Ricciardo", "Russell", "Sainz",
         "Stroll", "Tsunoda", "Verstappen", "Zhou")
DIGITS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
TEENS = ("Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen",
         "Eighteen", "Nineteen")
TENS = ("Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")
FIXED = {"You're leading.", "No timing for the car ahead.", "No timing for the car behind.",
         *(f"Plan {label} confirmed." for label in "ABC")}
NAMED = re.compile(r"([^,]+), (\d+)\.(\d) seconds (ahead|behind)\.")
UNNAMED = re.compile(r"The car (ahead|behind) is (\d+)\.(\d) seconds away\.")


def gap_phrase(whole, tenth):
    return f"{DIGITS[whole].capitalize()} point {DIGITS[tenth]} seconds."


def phrases():
    yield from sorted(FIXED)
    for side in ("ahead", "behind"):
        yield f"Gap {side}."
        yield from (f"{name} is {side}." for name in NAMES)
    for whole in range(10):
        for tenth in range(10):
            yield gap_phrase(whole, tenth)
    yield from TEENS
    yield from TENS
    yield from (f"Point {digit} seconds." for digit in DIGITS)


def clip_id(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build(runtime, speaker):
    folder = runtime / "bono/quick"
    folder.mkdir(parents=True, exist_ok=True)
    jobs = "".join(f"{clip_id(text)}\t{text}\n" for text in phrases())
    subprocess.run([speaker, "CPU", "render-clips"], input=jobs.encode("utf-8"), cwd=runtime, check=True)


@lru_cache(maxsize=192)
def clip_pcm(folder, text):
    with wave.open(str(folder / (clip_id(text) + ".wav"))) as clip:
        if (clip.getframerate(), clip.getnchannels(), clip.getsampwidth()) != (24000, 1, 2):
            raise ValueError("Unexpected quick-radio clip format")
        pcm = np.frombuffer(clip.readframes(clip.getnframes()), dtype="<i2")
    # Qwen can emit seconds of nearly silent tail after a short surname.
    # Trim only the outer silence; keep breaths and pauses within a phrase.
    if not pcm.size:
        raise ValueError("Empty quick-radio clip")
    levels = np.abs(pcm.astype(np.int32))
    voiced = np.flatnonzero(levels >= max(1, min(100, .04 * levels.max())))
    if not voiced.size:
        raise ValueError("Silent quick-radio clip")
    return pcm[max(0, voiced[0] - 840):voiced[-1] + 1921].tobytes()


def quick_audio(folder, line):
    if line in FIXED:
        parts = [line]
    elif named := NAMED.fullmatch(line):
        name, whole, tenth, side = named.groups()
        parts = [f"{name} is {side}."]
    elif unnamed := UNNAMED.fullmatch(line):
        side, whole, tenth = unnamed.groups()
        parts = [f"Gap {side}."]
    else:
        return None
    if line not in FIXED:
        number, digit = int(whole), int(tenth)
        if number >= 100:
            return None
        if number < 10:
            parts.append(gap_phrase(number, digit))
        elif number < 20:
            parts.extend([TEENS[number - 10], f"Point {DIGITS[digit]} seconds."])
        else:
            tens, unit = divmod(number, 10)
            parts.extend([TENS[tens - 2], gap_phrase(unit, digit) if unit else f"Point {DIGITS[digit]} seconds."])
    return assemble_clips(folder, parts)


def assemble_clips(folder, parts, *, pause_after_ms=None):
    chunks = []
    try:
        for index, part in enumerate(parts):
            chunks.append(clip_pcm(folder, part))
            if pause_after_ms and part in pause_after_ms and index + 1 < len(parts):
                # Cached audio is 24 kHz mono PCM16 (48 bytes per millisecond).
                chunks.append(bytes(48 * pause_after_ms[part]))
    except (OSError, EOFError, ValueError, wave.Error):
        return None
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((1, 2, 24000, 0, "NONE", ""))
        out.writeframes(b"".join(chunks))
    return buf.getvalue()


if __name__ == "__main__":
    runtime_path = Path(sys.argv[1]).resolve()
    executable = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else runtime_path / "vk3/voice-speaker.exe"
    build(runtime_path, executable)
