"""Read fresh live data for a short English driver radio reply."""

import json
import os

from websockets.sync.client import connect


def ask_engineer(port, text):
    with connect(f"ws://127.0.0.1:{port}/ws/live", proxy=None, open_timeout=3) as ws:
        packet = json.loads(ws.recv(timeout=5))
        frame = packet.get("frame") or {}
        if packet.get("status") != "Live" or frame.get("player", -1) < 0:
            return {"speech": "Waiting for live telemetry."}, frame, None
        ws.send(
            json.dumps(
                {
                    "type": "radio",
                    "key": os.environ["F125_RADIO_TURN_KEY"],
                    "question": text,
                    "session": frame["session"],
                }
            )
        )
        while True:
            packet = json.loads(ws.recv(timeout=95))
            if "radio" in packet:
                observation = packet.get("observation", frame)
                return packet["radio"], observation, observation.get("damagePercent")
