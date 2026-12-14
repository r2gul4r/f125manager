"""One local radio worker per dashboard server. UDP capture never waits for audio."""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from threading import Lock, Thread


class Microphone:
    def __init__(self, port, recordings):
        self.runtime = Path(
            os.getenv("F125_VOICE_DIR", Path(__file__).parent / "output/tts-q4-bench")
        )
        self.port, self.recordings = port, recordings
        self.process = None
        self.turn_key = None
        self.lock = Lock()
        self.status = "off"
        self.last_late = None
        self.late_actions = set()
        self.strategy_context = None
        self.strategy_events = set()
        self.result = {}

    def state(self):
        with self.lock:
            return {
                "enabled": self.process is not None,
                "status": self.status,
                **self.result,
            }

    def enable(self):
        with self.lock:
            if self.process is not None:
                return
            if not (self.runtime / "vk3/voice-speaker.exe").is_file():
                raise ValueError("Local voice runtime is missing")
            turn_key = secrets.token_urlsafe(32)
            env = {
                **os.environ,
                "PYTHONIOENCODING": "utf-8",
                "HF_HUB_OFFLINE": "1",
                "F125_RADIO_TURN_KEY": turn_key,
                "PYTHONPATH": str(self.runtime / "asr-libs"),
            }
            p = subprocess.Popen(
                [
                    sys.executable,
                    "-u",
                    str(Path(__file__).parent / "voice/worker.py"),
                    str(self.runtime),
                    str(self.port),
                    str(self.recordings),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.process, self.status, self.result = p, "warming", {}
            self.turn_key = turn_key
        Thread(target=self._read, args=(p,), daemon=True).start()

    def _read(self, p):
        try:
            for line in p.stdout:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                with self.lock:
                    if self.process is p:
                        self.status = item.pop("status")
                        self.result.update(item)
        finally:
            with self.lock:
                if self.process is p:
                    self.process = None
                    self.turn_key = None
                    self.status = "error"

    def press(self):
        with self.lock:
            if self.process is None:
                return False
            if self.status == "ready":
                try:
                    self.process.stdin.write("listen\n")
                    self.process.stdin.flush()
                    self.status = "opening"
                except (ValueError, OSError):
                    self.status = "error"
            return True

    def announce_late(self, session, tyre, lap, call):
        # All dashboard sockets share this worker. Drop busy or duplicate calls.
        identity = (session, tyre)
        catch = call.get("catchLaps")
        urgent = catch is not None and catch <= 2
        action = (call.get("kind"), call.get("target"), call["action"], call["tyre"] if call["action"] == "box" else None,
                  urgent, call.get("acceptanceKey"), call.get("eventKey"))
        with self.lock:
            if self.process is None or self.status != "ready":
                return False
            context = (session,call.get("acceptanceKey"))
            if context != self.strategy_context:
                self.strategy_context = context
                self.strategy_events.clear()
            event = call.get("eventKey")
            if event and event in self.strategy_events:
                return False
            if self.last_late:
                old_identity, old_lap, old_action = self.last_late
                if (old_identity, old_lap) != (identity, lap):
                    self.late_actions.clear()
                if old_identity == identity and old_lap <= lap and old_action == action:
                    return False
            if action in self.late_actions:
                return False
            try:
                self.process.stdin.write("announce " + json.dumps(call["speech"]) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError):
                self.status = "error"
                return False
            self.last_late = (identity, lap, action)
            self.late_actions.add(action)
            if event:
                self.strategy_events.add(event)
            self.status = "speaking"
            return True

    def disable(self):
        with self.lock:
            self.last_late = None
            self.late_actions.clear()
            self.turn_key = None
            p, self.process, self.status = self.process, None, "off"
            self.result = {}
        if p:
            try:
                p.stdin.close()
                p.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                p.kill()
                p.wait()
