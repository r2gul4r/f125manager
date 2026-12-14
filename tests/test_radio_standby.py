from itertools import islice
from threading import Event, Thread
from time import perf_counter

from voice.standby import Standby, standby_rotation


def test_varied_clips_cover_every_phrase_without_back_to_back_repeats():
    clips = [b"check", b"stand by", b"one moment"]
    rotation = standby_rotation(clips)
    previous = None
    for _ in range(30):
        cycle = list(islice(rotation, len(clips)))
        assert set(cycle) == set(clips)
        assert cycle[0] != previous
        previous = cycle[-1]
    assert list(islice(standby_rotation(clips[:1]), 2)) == [clips[0], clips[0]]
    assert list(standby_rotation([])) == []


def test_fast_reply_and_abandoned_turn_stay_quiet():
    plays = []
    turn = Standby(perf_counter() + 30, lambda: plays.append("standby"))
    turn.before_reply(.32)
    turn.finish()
    assert not plays
    aborted = Standby(perf_counter() + 30, lambda: plays.append("standby"))
    aborted.finish()
    assert not plays


def test_buffered_reply_expected_to_miss_deadline():
    plays = []
    turn = Standby(perf_counter() + 2, lambda: plays.append("standby") or True)
    turn.before_reply(3)
    turn.finish()
    assert turn.played and plays == ["standby"]


def test_slow_reply_waits_for_clip_to_finish_and_plays_it_once():
    started, release, replied = Event(), Event(), Event()
    def play():
        started.set()
        return release.wait(3)

    turn = Standby(perf_counter(), play)
    assert started.wait(3)
    def reply():
        turn.before_reply(3)
        replied.set()

    thread = Thread(target=reply)
    thread.start()
    try:
        assert not replied.wait(.03)
    finally:
        release.set()
        thread.join(3)
    assert replied.is_set() and turn.played


def test_muted_clip_is_not_retried_when_reply_arrives():
    attempts = []
    muted = Event()
    def play():
        attempts.append(1)
        muted.set()
        return False

    turn = Standby(perf_counter(), play)
    assert muted.wait(3)
    turn.before_reply(3)
    assert not turn.played and attempts == [1]
