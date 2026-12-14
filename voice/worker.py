"""Local push-to-talk worker. Only UDP-triggered turns open the microphone."""

import ctypes
import json
import struct
import subprocess
import sys
import time
import wave
import winsound
from pathlib import Path

import numpy as np
from answers import ask_engineer
from audio_io import Endpoint, listen, output_onset
from faster_whisper import WhisperModel
from faster_whisper.vad import get_vad_model
from input_device import selected
from queries import quick_topic, requested_plan, spoken_traffic_question
from radio_cue import cue_at_volume, load_radio_cue
from speech import FALLBACK, english_line
from standby import Standby, standby_rotation
from traffic_audio import quick_audio
from transcription import TurnTranscription
from volume import levels
from websockets.exceptions import WebSocketException

# Measured small/CPU recognition includes roughly four seconds from speech end.
# Leave short local commands room to answer without an acknowledgement.
STANDBY_AFTER_SECONDS = 5.0


def report(status, **fields):
    print(json.dumps(dict(status=status, **fields)), flush=True)


def own_children():
    # Kill native audio children even if the server is stopped during a turn.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    job = kernel.CreateJobObjectW(None, None)
    limits = ctypes.create_string_buffer(
        144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112
    )
    ctypes.c_uint32.from_buffer(limits, 16).value = 0x2000
    handle = ctypes.c_void_p(job)
    if not kernel.SetInformationJobObject(
        handle, 9, limits, len(limits)
    ) or not kernel.AssignProcessToJobObject(handle, ctypes.c_void_p(-1)):
        raise ctypes.WinError(ctypes.get_last_error())


def until(speaker, prefix):
    for line in speaker.stdout:
        if line.startswith(prefix):
            return line.strip()
    raise RuntimeError("Local speech synthesizer stopped")


def output_monitor(exe):
    try:
        return Endpoint(exe, "output")
    except (OSError, RuntimeError) as exc:
        print(f"Radio loopback measurement unavailable: {exc}", file=sys.stderr, flush=True)
        return None


def transcribe_question(model, audio):
    segments, _ = model.transcribe(
        audio, beam_size=4, condition_on_previous_text=False,
        hotwords="set plan A, set plan B, set plan C, when is pit in, when is pit stop, "
                 "tyre state, driver in front, driver behind, gap ahead, pit window, front wing, "
                 "플랜 에이 선택, 플랜 비, 플랜 씨, 타이어 상태, 앞차, 뒷차, 피트, 앞날개",
    )
    text = " ".join(s.text.strip() for s in segments).strip()
    if quick_topic(text) == "clarify_stop":
        # Retry the same audio without hints. Only accept an unambiguous timing question.
        retry, _ = model.transcribe(audio, language="en", beam_size=5, condition_on_previous_text=False)
        alternative = " ".join(s.text.strip() for s in retry).strip()
        if quick_topic(alternative) == "next_stop":
            return alternative
    return text


def main():
    runtime, port, folder = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
    own_children()
    exe = runtime / "vk3/voice-endpoint-v2.exe"
    if not exe.exists():
        exe = runtime / "vk3/voice-endpoint.exe"
    if not exe.exists():
        raise RuntimeError("Audio endpoint executable missing")
    model_name = "small"
    model = WhisperModel(
        model_name,
        download_root=str(runtime / "asr-model"),
        local_files_only=True,
        device="cpu",
        compute_type="int8",
        cpu_threads=4,
    )
    vad = get_vad_model()
    vad(np.zeros(4096, np.float32))
    try:
        cue = load_radio_cue()
    except (OSError, ValueError, struct.error) as exc:
        print(f"Radio activation sound unavailable: {exc}", file=sys.stderr, flush=True)
        cue = None

    def play_chime():
        percent = levels(folder)["cue"]
        if cue and percent:
            sound = cue_at_volume(cue, percent)
            try:
                winsound.PlaySound(sound, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
            except RuntimeError as exc:
                print(f"Radio activation sound unavailable: {exc}", file=sys.stderr, flush=True)

    def on_listening():
        report("listening", error="", heard="", answer="", latencyMs=None,
               playbackUnderruns=None, playbackBufferCount=None, synthesisMs=None, cachedAudio=False, standbyPlayed=False)

    speaker = subprocess.Popen(
        [runtime / "vk3/voice-speaker.exe", "CPU", "1000000"],
        cwd=runtime,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        standby_clips = []
        if until(speaker, "READY") == "READY standby":
            bono = runtime / "bono"
            paths = [bono / "radio-standby.wav", *sorted(bono.glob("radio-standby-[0-9]*.wav"))]
            standby_clips = [path.read_bytes() for path in paths]
        rotation = standby_rotation(standby_clips)

        def play_standby():
            try:
                percent = levels(folder)["voice"]
                if not percent:
                    return False
                sound = cue_at_volume(next(rotation), percent)
                winsound.PlaySound(sound, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
                return True
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"Radio standby unavailable: {exc}", file=sys.stderr, flush=True)
                return False

        report("ready", asrModel=model_name, asrDevice=model.model.device,
               standbyAvailable=bool(standby_clips), standbyClipCount=len(standby_clips))
        for cmd in sys.stdin:
            if cmd.startswith("announce "):
                line = " ".join(json.loads(cmd.removeprefix("announce ")).split())[:240]
                percent = levels(folder)["voice"]
                report("speaking", answer=line)
                if percent:
                    speaker.stdin.write(f"{percent}\t{line}\n")
                    speaker.stdin.flush()
                    status = until(speaker, "RUN ").split()
                    failed = int(status[status.index("rc") + 1]) != 0
                    until(speaker, "READY")
                    if failed:
                        report("ready", error="Windows playback failed")
                        continue
                report("ready", error="")
                continue
            if cmd.strip() != "listen":
                continue
            standby = None
            try:
                device = selected(folder)["id"]
                if device and exe.name == "voice-endpoint.exe":
                    raise ValueError("선택한 마이크를 사용하려면 voice/build.cmd를 실행해.")
                recognition = TurnTranscription(lambda audio: transcribe_question(model, audio))
                try:
                    audio, end = listen(exe, vad, play_chime, on_listening, device, recognition.preview)
                    endpointed = time.perf_counter()
                    report("transcribing")
                    text, recognition_ms = recognition.finish(audio, end)
                    asr = time.perf_counter()
                finally:
                    recognition.close()
                if not text:
                    raise ValueError("음성이 인식되지 않았어. 다시 말해줘.")
                question = spoken_traffic_question(text)
                immediate = quick_topic(question) in ("ahead", "behind") or bool(requested_plan(question))
                if standby_clips and not immediate:
                    standby = Standby(end + STANDBY_AFTER_SECONDS, play_standby)
                report("thinking", heard=text)
                turn, frame, damage = ask_engineer(port, question)
                line = english_line(turn["speech"]) or FALLBACK
                percent = levels(folder)["voice"]
                report(
                    "speaking",
                    heard=text,
                    answer=line,
                    lap=frame.get("lap"),
                    damagePercent=damage,
                    proposalId=turn.get("proposalId"),
                )
                if percent == 0:
                    if standby:
                        standby.finish()
                    report(
                        "ready",
                        standbyPlayed=bool(standby and standby.played),
                        latencyMs=None,
                        submittedMs=None,
                        error=turn.get("error", ""),
                    )
                    continue
                # Start the bounded loopback capture when the reply is ready,
                # so a slow CPU synth cannot exhaust its capture window.
                out = None if standby else output_monitor(exe)
                try:
                    clip = quick_audio(runtime / "bono/quick", line) if immediate else None
                    if clip is not None:
                        sound = cue_at_volume(clip, percent)
                        first_queue = playback = time.perf_counter()
                        try:
                            winsound.PlaySound(sound, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
                        except RuntimeError as exc:
                            print(f"Quick radio playback failed: {exc}", file=sys.stderr, flush=True)
                            clip = None
                        else:
                            (runtime / "bono/mic-reply.wav").write_bytes(sound)
                            synthesis_ms, buffers, underruns = 0, 1, None
                    if clip is None:
                        prefix = "radio\t" if standby else ""
                        speaker.stdin.write(f"{prefix}{percent}\t{line}\n")
                        speaker.stdin.flush()
                        event = until(speaker, ("AUDIO", "RUN "))
                        if event.startswith("AUDIO "):
                            out = output_monitor(exe)
                            standby.before_reply(float(event.split()[1]))
                            speaker.stdin.write("go\n")
                            speaker.stdin.flush()
                            event = until(speaker, "RUN ")
                        log = event.split()
                        queued = float(log[log.index("queued") + 1])
                        if queued < 0 or int(log[log.index("rc") + 1]):
                            raise RuntimeError("Windows playback failed")
                        first_queue = float(log[3]) + queued
                        playback = float(log[3]) + float(log[log.index("playback") + 1]) if "playback" in log else first_queue
                        underruns = int(log[log.index("underruns") + 1]) if "underruns" in log else None
                        buffers = int(log[log.index("buffers") + 1]) if "buffers" in log else None
                        synthesis_ms = round(float(log[log.index("seconds") + 1]) * 1000)
                        until(speaker, "READY")
                finally:
                    if out is not None:
                        out.close()
                match = None
                if out is not None:
                    with wave.open(str(runtime / "bono/mic-reply.wav")) as w:
                        samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2") / 32768
                        match = output_onset(out, samples, w.getframerate(), playback)
                report(
                    "ready",
                    latencyMs=round((match - end) * 1000)
                    if match is not None
                    else None,
                    endpointMs=round((endpointed - end) * 1000),
                    recognitionMs=recognition_ms,
                    recognitionAfterEndpointMs=round((asr - endpointed) * 1000),
                    submittedMs=round((first_queue - end) * 1000),
                    playbackUnderruns=underruns,
                    playbackBufferCount=buffers,
                    synthesisMs=synthesis_ms,
                    cachedAudio=clip is not None,
                    standbyPlayed=bool(standby and standby.played),
                    error=turn.get("error", ""),
                )
            except (
                OSError,
                ValueError,
                RuntimeError,
                TimeoutError,
                WebSocketException,
            ) as exc:
                if speaker.poll() is not None:
                    raise
                if standby:
                    standby.finish()
                report("ready", error=str(exc), standbyPlayed=bool(standby and standby.played))
            finally:
                if standby:
                    standby.finish()
    finally:
        speaker.kill()
        speaker.wait()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        report("error", error=str(exc))
        raise
