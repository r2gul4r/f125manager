"""Pit-call deadline from this branch's observed pit-flag transitions."""

from collections import deque
from math import isfinite
from statistics import median

# The spoken instruction has to arrive before the lane marker. These are
# explicit engineering budgets in ms, not a claimed measurement of playback.
SAMPLE_MS = 400
RADIO_DEBOUNCE_MS = 650
BOX_INSTRUCTION_MS = 1800
DRIVER_RESPONSE_MS = 1200
NOTICE_MS = SAMPLE_MS + RADIO_DEBOUNCE_MS + BOX_INSTRUCTION_MS + DRIVER_RESPONSE_MS


class PitApproach:
    def __init__(self):
        self.branch = self.tick = None
        self.previous = {}
        self.crossings = deque(maxlen=32)

    @staticmethod
    def point(c, length):
        distance = c.get("distance")
        if distance is None or not isfinite(distance) or not 0 <= distance <= length:
            return None
        return (c.get("lap"), distance, c.get("pit"))

    def observe(self, raw, me):
        length = raw.get("length")
        if (
            not length
            or length <= 0
            or not me
            or raw.get("handoff")
            or raw.get("spectating")
        ):
            return None
        key = (
            raw.get("uid"),
            raw.get("epoch"),
            raw.get("timingBranch"),
            raw.get("track"),
            length,
        )
        if self.branch != key:
            self.previous.clear()
            self.crossings.clear()
            self.branch = key
            self.tick = None
        tick = raw.get("timingFrame")
        if tick is not None and tick != self.tick and not raw.get("paused"):
            current = {c["slot"]: self.point(c, length) for c in raw["cars"]}
            if self.tick is not None and 0 < tick - self.tick <= 60:
                for slot, point in current.items():
                    last = self.previous.get(slot)
                    # Use the pre-entry side of the bracket. Reject teleports
                    # and gaps through the finish line or missing timing data.
                    if (
                        point
                        and last
                        and point[2]
                        and last[2] is False
                        and point[0] == last[0]
                        and 0 <= point[1] - last[1] <= 115
                    ):
                        self.crossings.append(last[1])
            self.previous = current
            self.tick = tick
        point, speed = self.point(me, length), me.get("speed")
        if (
            not point
            or not speed
            or speed <= 0
            or speed > 450
            or not isfinite(speed)
            or point[2]
        ):
            return None
        entry = median(self.crossings) if self.crossings else length
        remaining = round(3600 * (entry - point[1]) / speed)
        budget = NOTICE_MS + max(0, raw.get("ageMs") or 0)
        return {
            "source": "pit_flags" if self.crossings else "timing_line",
            "samples": len(self.crossings),
            "metres": round(entry),
            "etaMs": remaining,
            "noticeMs": budget,
            "late": remaining <= budget,
        }


def is_rollover(previous, current, lap):
    """Unserved, identical work renewed at the next opportunity."""
    return bool(
        previous
        and current
        and previous[0][0] < lap == current[0][0]
        and previous[0][1] == current[0][1]
        and previous[1:] == current[1:]
    )
