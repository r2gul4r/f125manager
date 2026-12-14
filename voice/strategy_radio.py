"""Output-only Bono race radio. One playback worker serves the whole local app."""

import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import wave
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Condition, Thread
from time import monotonic

from pit_approach import RADIO_DEBOUNCE_MS, is_rollover
from voice import volume
from voice.queries import COMPOUND
from voice.traffic_audio import assemble_clips, clip_id

TRAINING = Path(__file__).resolve().parents[1] / "output/engineer-dubbing/training"
PIT_REFERENCE = "clean/bono/20240825_153128-0.wav"
PIT_REMINDER_LAPS = 3
DIRECTION_OFFERS = {
    "A": "We're going for the overcut.",
    "B": "We're going for the undercut.",
}
PLAN_SWITCHES = {
    "A": "Plan A, Plan A. Let's switch to the overcut.",
    "B": "Plan B, Plan B. Let's switch to the undercut.",
    "C": "Plan C, Plan C. Let's switch to the contingency strategy.",
}
CHANGE = "Our plan has changed."
FINAL = "Final lap."
PRIMARY_SWITCH = "Plan A, Plan A. Let's switch to the primary strategy."
SWITCH_PAUSES_MS = {line.rsplit(". ", 1)[-1]: 450 for line in PLAN_SWITCHES.values()}
SWITCH_PAUSES_MS[PRIMARY_SWITCH.rsplit(". ", 1)[-1]] = 450


@dataclass(frozen=True)
class BonoReference:
    folder: Path
    command: tuple

    @classmethod
    def load(cls, runtime, training=TRAINING):
        rows = json.loads((training / "manifest.json").read_text(encoding="utf-8"))
        text = next(
            (
                r["text"]
                for r in rows
                if r["wav"] == PIT_REFERENCE and r["speaker"] == "bono"
            ),
            None,
        )
        if not text:
            raise ValueError("Missing transcript for the clean Bono pit reference")
        with wave.open(str(training / PIT_REFERENCE)) as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (
                24000,
                1,
                2,
            ):
                raise ValueError("Bono reference must be 24 kHz mono PCM16")
            pcm = wav.readframes(wav.getnframes())
            if not pcm or len(pcm) != 2 * wav.getnframes():
                raise ValueError("Incomplete Bono reference")
        key = hashlib.sha256(text.encode() + b"\0" + pcm).hexdigest()
        bank = Path("bono", "strategy", key)
        folder = runtime / bank
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / "reference.pcm"
        if not target.is_file() or target.read_bytes() != pcm:
            with NamedTemporaryFile(dir=folder, delete=False) as tmp:
                tmp.write(pcm)
            Path(tmp.name).replace(target)
        command = (
            runtime / "vk3/voice-speaker.exe",
            "CPU",
            "render-clips",
            str(bank / target.name),
            text,
            str(bank),
        )
        return cls(folder, command)


def voice_directory():
    return Path(
        os.getenv(
            "F125_VOICE_DIR",
            Path(__file__).resolve().parents[1] / "output/tts-q4-bench",
        )
    ).resolve()


def prepare_clips(runtime):
    reference = BonoReference.load(runtime)
    folder = reference.folder
    phrases = [
        *DIRECTION_OFFERS.values(),
        *message_clips(PRIMARY_SWITCH),
        "We're on the one-stop.",
        "Plan A.",
        "Plan C.",
        *(part for line in PLAN_SWITCHES.values() for part in message_clips(line)),
        CHANGE,
        FINAL,
        "Stay out.",
        "Box next lap.",
        "No more stops after that.",
        "Radio check.",
        "Recommendation.",
        "Box this lap.",
        "Waiting for a pit strategy.",
        "Stay out to the flag.",
    ]
    phrases.extend(f"Box on lap {lap}." for lap in range(1, 79))
    phrases.extend(f"Box in {laps} laps." for laps in range(2, 79))
    for tyre in COMPOUND.values():
        phrases.extend(
            [
                f"{tyre.capitalize()} tyres.",
                f"Stay out to the flag on the {tyre} tyres.",
                f"Box next lap for {tyre} tyres.",
                f"Box this lap for {tyre} tyres.",
            ]
        )
    jobs = "".join(
        f"{clip_id(line)}\t{line}\n"
        for line in phrases
        if not (folder / (clip_id(line) + ".wav")).is_file()
    )
    if jobs:
        subprocess.run(
            reference.command,
            cwd=runtime,
            input=jobs.encode(),
            check=True,
        )


def message_clips(line):
    parts = []
    for sentence in line.removesuffix(".").split(". "):
        if sentence.startswith("Box on lap ") and " for " in sentence:
            when, compound = sentence.split(" for ", 1)
            parts.extend([when + ".", compound.capitalize() + "."])
        else:
            parts.append(sentence + ".")
    return parts


def stop_call(lap, stop):
    at, code = stop
    gap = at - lap
    when = "this lap" if gap <= 0 else "next lap" if gap == 1 else f"on lap {at}"
    return f"Box {when} for {COMPOUND[code]} tyres."


def schedule(stops):
    return tuple((s["lap"], s["tyre"]) for s in stops)


@dataclass(frozen=True)
class RaceCall:
    session: str
    lap: int
    kind: str
    direction: str | None
    plan: tuple
    remaining: tuple
    line: str
    final: bool
    automatic: bool = False
    observed_stops: tuple = ()
    revision: int = 0

    def message(self, heard=None):
        return self.delivery(heard)[1]

    def delivery(self, heard=None):
        """Carry only an unchanged delivered instruction across a rewind.

        Keep its original lap. A later revision must still be announced as a
        change even if this branch did not need another introduction.
        """
        previous = heard if heard and heard.session == self.session else None
        # Replaying the out-lap can create a fresh service checkpoint. It
        # still describes the same completed stop and the same fitted set.
        same_finish = (
            heard and self.kind == heard.kind == "plan" and self.lap == heard.lap
            and self.observed_stops and not self.remaining and not self.final
            and self.line == heard.line
        )
        # A rewind may leave the same committed instruction in force. Reuse
        # only what was already delivered on this lap or an earlier one.
        if (not previous and heard and self.automatic and heard.automatic
                and self.kind == heard.kind and self.kind in ("plan", "rain") and self.revision
                and (self.revision == heard.revision or same_finish) and self.lap >= heard.lap
                and self.session.partition("/")[0] == heard.session.partition("/")[0]
                and self.direction == heard.direction and self.plan == heard.plan
                and self.remaining == heard.remaining and self.observed_stops == heard.observed_stops):
            previous = replace(heard, session=self.session, revision=self.revision)
        return previous or heard, self._message(previous)

    def _message(self, previous):
        if self.kind == "offer":
            return self.session.partition("/")[0], 0, self.line
        if self.kind == "rain":
            # A moving weather estimate is not another box instruction.
            if previous and previous.kind == "rain":
                return None
            return self.session, self.lap, self.line
        line = self.line
        distant = bool(self.remaining and self.remaining[0][0] - self.lap > PIT_REMINDER_LAPS)
        introduction = self.automatic and previous is None and bool(self.remaining) and not self.final
        if introduction:
            at, code = self.remaining[0]
            intro = (
                DIRECTION_OFFERS["B"]
                if self.direction == "B"
                else "We're on the one-stop."
                if len(self.plan) == 1
                else f"Plan {self.direction}."
            )
            if distant:
                line = "Stay out."
            elif at > self.lap + 1:
                line = f"Stay out. Box in {at - self.lap} laps. {COMPOUND[code].capitalize()} tyres."
            line = f"{intro} {line}"
        changed = False
        if previous:
            same_lap = previous.lap == self.lap
            old_plan = previous.kind in ("offer", "plan")
            switched = (
                old_plan
                and self.kind == "plan"
                and self.direction != previous.direction
            )
            revised = (
                old_plan
                and self.kind == "plan"
                and self.remaining != previous.remaining
                and (
                    self.remaining[:1] != previous.remaining[:1]
                    if previous.kind == "offer"
                    else self.plan != previous.plan
                )
            )
            if revised and self.automatic and previous.automatic:
                count = len(self.observed_stops) - len(previous.observed_stops)
                if (
                    0 < count <= len(previous.remaining)
                    and self.remaining == previous.remaining[count:]
                    and all(
                        was == fitted and abs(at - lap) <= 2
                        for (at, was), (lap, fitted) in zip(
                            previous.remaining, self.observed_stops[-count:]
                        )
                    )
                ):
                    revised = False
            if self.automatic and previous.automatic and self.kind == previous.kind == "plan":
                if (self.observed_stops == previous.observed_stops
                        and is_rollover(previous.remaining, self.remaining, self.lap)):
                    # A renewed opportunity still needs the actionable box
                    # instruction. It is the same work, not another change.
                    switched = revised = False
                if (not self.remaining and not previous.remaining and not self.final
                        and self.observed_stops == previous.observed_stops and self.line == previous.line):
                    return None
            if switched or revised:
                changed = True
                details = [CHANGE]
                if switched:
                    details.append(
                        PRIMARY_SWITCH
                        if self.automatic and self.direction == "A"
                        else PLAN_SWITCHES[self.direction]
                    )
                details.append(line)
                if revised and self.remaining[:1] == previous.remaining[:1]:
                    details.extend(
                        stop_call(self.lap, stop) for stop in self.remaining[1:]
                    )
                    if len(self.remaining) == 1 and len(previous.remaining) > 1:
                        details.append("No more stops after that.")
                line = " ".join(details)
            elif same_lap and previous.kind != "rain" and (not self.final or previous.final):
                return None
        if distant and not (introduction or changed):
            if not self.final:
                return None
            line = ""
        if self.final and not (previous and previous.final):
            line = (FINAL + " " + line).strip()
        return (self.session, self.lap, line) if line else None


def race_call(frame):
    if (
        not frame
        or not frame.get("isRace")
        or frame.get("mode") != "race"
        or frame.get("flag") == "RED"
        or frame.get("raceFinished")
        or frame.get("paused")
        or frame.get("awaitingStint")
        or frame["player"] < 0
    ):
        return None
    session, lap = str(frame["session"]), frame["lap"]
    final = lap > 0 and lap == frame.get("totalLaps")
    car = frame["cars"][frame["player"]]
    information = RaceCall(session, lap, "info", None, (), (), "", final)
    if (frame.get("rainWatch") and frame.get("automaticStrategy") and not final
            and not frame.get("autoUpdate") and not car.get("pit")
            and "serve_penalty" not in frame.get("raceAdvice", {})):
        return RaceCall(session, lap, "rain", None, (), (), "Stay out.", False, True,
                        revision=frame.get("planRevision", 0))
    if frame.get("pendingPitReview") or frame.get("autoUpdate"):
        return information if final else None
    if car.get("pit") or "serve_penalty" in frame.get("raceAdvice", {}):
        return information if final else None
    forecast = frame.get("forecast") or {}
    direction = frame.get("activeDirection")
    stops = frame.get("acceptedStops")
    prefix = ""
    if not direction:
        if frame.get("automaticStrategy"):
            return information if final else None
        label = forecast.get("recommended")
        row = next(
            (
                p
                for p in forecast.get("plans", ())
                if p["id"] == label
                and not p.get("codexExpired")
                and not p.get("tyreIssues")
                and p.get("directionAvailable") is not False
            ),
            None,
        )
        if frame.get("directionMode"):
            if final:
                return information
            if not row or label not in DIRECTION_OFFERS:
                return None
            proposed = schedule(row["stops"])
            if not proposed:
                instruction = "Stay out to the flag."
            else:
                delta = proposed[0][0] - lap
                if delta <= 0:
                    if proposed[0][1] not in COMPOUND:
                        return None
                    instruction = stop_call(lap, proposed[0])
                elif delta > PIT_REMINDER_LAPS:
                    instruction = "Stay out."
                else:
                    timing = "Box next lap." if delta == 1 else f"Box in {delta} laps."
                    instruction = "Stay out. " + timing
            return RaceCall(
                session,
                lap,
                "offer",
                label,
                proposed,
                proposed,
                DIRECTION_OFFERS[label] + " " + instruction,
                False,
            )
        if row and (stops is None or frame.get("holdingPlan") is False):
            stops = row["stops"]
            prefix = "Recommendation. "
    remaining = schedule(stops or ())
    if frame.get("automaticStrategy") and remaining and remaining[0][0] < lap:
        return information if final else None
    if any(code not in COMPOUND for _, code in remaining):
        return information if final else None
    if stops is None:
        line = "" if final else "Waiting for a pit strategy."
    elif not remaining:
        tyre = COMPOUND.get(car.get("tyre"))
        line = (
            f"Stay out to the flag on the {tyre} tyres."
            if tyre
            else "Stay out to the flag."
        )
    else:
        line = stop_call(lap, remaining[0])
    committed = schedule((frame.get("plan") or {}).get("stops", stops or ()))
    return RaceCall(
        session,
        lap,
        "plan" if direction else "info",
        direction,
        committed,
        remaining,
        prefix + line,
        final,
        bool(frame.get("automaticStrategy")),
        schedule(frame.get("observedStints", ())),
        frame.get("planRevision", 0),
    )


def strategy_message(frame):
    call = race_call(frame)
    return call.message() if call else None


class StrategyRadio:
    def __init__(self, recordings):
        self.recordings = recordings
        self.runtime = voice_directory()
        self.condition = Condition()
        self.current = self.spoken = None
        self.offered_session = None
        self.heard = self.pending_call = None
        self.trace = self.trace_info = None
        self.ready_at = 0.0
        self.closed = False
        self.process = None
        self.error = ""
        self.worker = Thread(target=self._run, name="bono-strategy-tts", daemon=True)
        self.worker.start()

    @cached_property
    def reference(self):
        return BonoReference.load(self.runtime)

    def preview(self):
        return (self.reference.folder / (clip_id("Radio check.") + ".wav")).read_bytes()

    def observe(self, frame):
        call = race_call(frame)
        with self.condition:
            if frame and call and self.trace:
                from strategy_trace import context
                self.trace_info = context(frame)
            else:
                self.trace_info = None
            message = None
            if call:
                self.heard, message = call.delivery(self.heard)
            self.update(message, call)

    def update(self, message, call=None):
        with self.condition:
            if message and message[1] == 0 and message[0] == self.offered_session:
                message = None
            self.pending_call = call
            if message != self.current:
                self.current = message
                self.ready_at = monotonic() + RADIO_DEBOUNCE_MS / 1000
                self.condition.notify()

    def close(self):
        with self.condition:
            self.closed = True
            if self.process is not None:
                self.process.kill()
            self.condition.notify()
        self.worker.join()

    def _clip(self, line):
        folder = self.reference.folder
        parts = message_clips(line)
        prepared = assemble_clips(folder, parts, pause_after_ms=SWITCH_PAUSES_MS)
        if prepared:
            return prepared
        missing = [
            part
            for part in dict.fromkeys(parts)
            if not (folder / f"{clip_id(part)}.wav").is_file()
        ]
        if not missing:
            raise ValueError("Invalid Bono strategy audio for " + line)
        jobs = "".join(f"{clip_id(part)}\t{part}\n" for part in missing)
        with self.condition:
            if self.closed:
                return None
            proc = subprocess.Popen(
                self.reference.command,
                cwd=self.runtime,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.process = proc
        try:
            proc.communicate(jobs.encode(), timeout=60 * len(missing))
            if proc.returncode:
                raise RuntimeError(f"Bono synthesis failed ({proc.returncode})")
        finally:
            proc.kill()
            proc.wait()
            with self.condition:
                self.process = None
        prepared = assemble_clips(folder, parts, pause_after_ms=SWITCH_PAUSES_MS)
        if not prepared:
            raise ValueError("Incomplete Bono strategy audio for " + line)
        return prepared

    @staticmethod
    def _play(clip, percent):
        import winsound

        from voice.radio_cue import cue_at_volume

        winsound.PlaySound(
            cue_at_volume(clip, percent), winsound.SND_MEMORY | winsound.SND_NODEFAULT
        )

    def _run(self):
        while True:
            with self.condition:
                while not self.closed:
                    pending = self.current is not None and self.current != self.spoken
                    delay = self.ready_at - monotonic()
                    if pending and delay <= 0:
                        break
                    self.condition.wait(max(0, delay) if pending else None)
                if self.closed:
                    return
                message = self.current
                call = self.pending_call
                info = self.trace_info
            try:
                level = volume.levels(self.recordings)["voice"]
                clip = self._clip(message[2]) if level else None
                with self.condition:
                    if self.closed or message != self.current:
                        continue
                level = volume.levels(self.recordings)["voice"]
                if clip and level:
                    self._play(clip, level)
                if self.trace and info:
                    self.trace.radio(info, "played" if clip and level else "muted" if not level else "missing", message[2])
                with self.condition:
                    self.spoken = message
                    if call:
                        self.heard = call
                    if message[1] == 0:
                        self.offered_session = message[0]
                        if self.current and self.current[:2] == message[:2]:
                            self.current = message
                    if self.pending_call:
                        self.heard, pending = self.pending_call.delivery(self.heard)
                        self.update(pending, self.pending_call)
                self.error = ""
            except (
                OSError,
                RuntimeError,
                subprocess.SubprocessError,
                ImportError,
                sqlite3.Error,
                wave.Error,
                EOFError,
                ValueError,
            ) as exc:
                if self.closed:
                    return
                if self.trace and info and self.error != str(exc):
                    self.trace.radio(info, "failed", message[2])
                if self.error != str(exc):
                    logging.getLogger(__name__).warning("Strategy radio: %s", exc)
                self.error = str(exc)
                with self.condition:
                    if message == self.current:
                        self.ready_at = monotonic() + 30


if __name__ == "__main__":
    prepare_clips(voice_directory())
