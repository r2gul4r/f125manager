from types import SimpleNamespace

import numpy as np
import pytest

from voice import audio_io, input_device


def test_input_selection_survives_disconnect_and_reconnect(tmp_path, monkeypatch):
    devices = [{"id":"yeti-id","label":"Mic"},{"id":"headset-id","label":"Mic"}]
    monkeypatch.setattr(input_device, "devices", lambda _: devices)
    input_device.initialize(tmp_path)
    assert not input_device.selected(tmp_path)["id"]
    input_device.choose(tmp_path, None, "headset-id")
    devices.pop()
    with pytest.raises(ValueError):
        input_device.choose(tmp_path, None, "missing")
    input_device.initialize(tmp_path)
    assert input_device.selected(tmp_path) == {"id":"headset-id","label":"Mic"}
    input_device.choose(tmp_path, None, "")
    assert not input_device.selected(tmp_path)["id"]


@pytest.mark.parametrize("chime", [1., 0.], ids=["audible", "muted"])
@pytest.mark.parametrize("intervals", [
    [(0.1, 0.32)],                         # why
    [(0.2, 0.95), (1.45, 2.4)],            # driver in front ... when we box
    [(0.2, 0.8), (2.1, 2.6)],              # 1.3 seconds between "set plan" and the letter
    [(1.0, 1.5)],                          # driver starts after the old fixed cutoff
    [],                                    # no speech
    [(0.1, 15.)],                          # no endpoint: never act on a truncated call
])
def test_radio_listens_until_end_of_utterance(monkeypatch, chime, intervals):
    clock = 0.
    rate = 48000

    def play_chime():
        nonlocal clock
        clock += chime

    def listening():
        assert clock == chime

    def wait(delay):
        nonlocal clock
        clock += delay
        return False

    def signal():
        t = np.arange(round(clock * rate)) / rate - chime
        samples = np.zeros(len(t))
        samples[t < 0] = -1.
        for i, (start, end) in enumerate(intervals):
            samples[(t >= start) & (t < end)] = i + 1
        return 0., samples

    def vad(samples):
        assert samples.min() >= 0
        return samples.reshape(-1, 512).max(axis=1)

    devices = []
    mic = SimpleNamespace(rate=rate, signal=signal, close=lambda: devices.append("closed"),
                          done=SimpleNamespace(is_set=lambda: False, wait=wait))
    def open_endpoint(exe, kind, device):
        devices.append((kind, device))
        return mic
    monkeypatch.setattr(audio_io, "Endpoint", open_endpoint)
    monkeypatch.setattr(audio_io, "time", SimpleNamespace(perf_counter=lambda: clock))
    previews = []
    def preview(audio, end):
        previews.append((float(audio.max()), end))

    if intervals and intervals[-1][1] < audio_io.MAX_LISTEN_SECONDS:
        audio, end = audio_io.listen(None, vad, play_chime, listening, "headset-id", preview)
        assert end == pytest.approx(chime + intervals[-1][1], abs=.033)
        assert audio.min() >= 0 and audio.max() == len(intervals)
        assert clock - end >= audio_io.END_SILENCE
        assert previews[-1] == (float(len(intervals)), end)
        if len(intervals) > 1 and intervals[1][0] - intervals[0][1] >= 1:
            assert any(peak == 1 and earlier < end for peak, earlier in previews)
    else:
        with pytest.raises(ValueError):
            audio_io.listen(None, vad, play_chime, listening, "headset-id")
    assert devices == [("mic", "headset-id"), "closed"]
