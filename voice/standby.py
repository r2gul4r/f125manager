"""One cached acknowledgement per slow push-to-talk turn."""

from random import shuffle
from threading import Timer
from time import perf_counter


def standby_rotation(clips):
    """Play each available clip once before reshuffling, including across cycles."""
    previous = None
    while clips:
        cycle = list(clips)
        shuffle(cycle)
        if len(cycle) > 1 and cycle[0] == previous:
            cycle[0], cycle[-1] = cycle[-1], cycle[0]
        yield from cycle
        previous = cycle[-1]


class Standby:
    def __init__(self, deadline, play):
        self.deadline = deadline
        self.play = play
        self.played = False
        self.attempted = False
        self.timer = Timer(max(0., deadline - perf_counter()), self._play_once)
        self.timer.start()

    def _play_once(self):
        self.attempted = True
        self.played = self.play()

    def finish(self):
        # cancel only affects a pending timer. If playback already started,
        # join lets the entire acknowledgement finish before the reply.
        self.timer.cancel()
        self.timer.join()

    def before_reply(self, buffer_seconds):
        self.finish()
        if not self.attempted and perf_counter() + buffer_seconds >= self.deadline:
            self._play_once()
