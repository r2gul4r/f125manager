"""The user-facing risk forecast and a realised exit have different targets."""

import json
import struct

import delay_scores as scores
import pytest


def sample():
    return {
        "rank": 1,
        "band": [1, 1],
        "mass": [1, 0, 0],
        "extraSecond": 2,
        "delayRisk": {
            "n": 4,
            "probes": [
                [1, 0, 0, 0],
                [2, 1, 1000000, 0],
                [3, 2, 1000000, 1000000],
                [3, 2, 1000000, 1000000],
            ],
            "mass": [0.5, 0.25, 0.25],
            "band": [1, 3],
            "estimate": [2, 0.75, 500000, 250000],
            "excess": [[0, 1000], [0, 2000]],
        },
    }


def test_tail_target_uses_the_same_frozen_baseline_for_both_prices():
    original = sample()
    scores.check_risk(original)
    detail = scores.phase_price({"actual": 3}, {"exitOrder": original})
    assert detail["down2"] == 1
    assert detail["existingP2"] == 0 and detail["adjustedP2"] == 0.25
    assert detail["existingRps"] == 2
    assert detail["adjustedRps"] == 0.5**2 + 0.75**2
    assert detail["normalInBand"] == 0 and detail["inBand"] == 1
    assert detail["width"] == 2 and detail["normalWidth"] == 0
    # No empirical price means no estimated probability or artificial gain.
    original["delayRisk"] = {"n": 3, "probes": original["delayRisk"]["probes"]}
    scores.check_risk(original)
    detail = scores.phase_price({"actual": 3}, {"exitOrder": original})
    assert detail["method"] == "no_cohort" and detail["adjustedRps"] == 2
    assert "lostMean" not in detail


@pytest.mark.parametrize(
    "field,value",
    [
        ("n", 3),
        ("mass", [1.0, 0.1, 0.1]),
        ("estimate", [2, 1, 10, 11]),
        ("estimate", [2, 1, 1000001, 0]),
    ],
)
def test_broken_probabilities_fail_scoring(field, value):
    p = sample()
    p["delayRisk"][field] = value
    with pytest.raises(ValueError):
        scores.check_risk(p)


def test_flow_check_rejects_missing_frames_rewinds_and_crossings_after_cutoff(
    tmp_path, monkeypatch
):
    (tmp_path / "manifest.json").write_text(
        json.dumps({"format": 2025}), encoding="utf8"
    )

    def packet(ms, tick):
        wire = bytearray(29 + 57 * 22)
        struct.pack_into("<fI", wire, 15, ms / 1000, tick)
        for slot, distance in enumerate((300, 300 if ms >= 1100 else 280)):
            pos = 29 + slot * 57
            struct.pack_into("<f", wire, pos + 20, distance)
            wire[pos + 32] = slot + 1
            wire[pos + 33] = 5
            wire[pos + 45] = 2
        return ms, bytes(wire)

    def check(frames):
        monkeypatch.setattr(scores.rejoin_outcomes, "window", lambda *_: iter(frames))
        return scores.traffic_after_exit(
            tmp_path, {"id": "."}, {"exitMs": 0, "actual": 1}, {"slot": 0}
        )

    stream = [packet(t, t) for t in range(0, 4200, 100)]
    assert check(stream) == {1000: 0, 2000: 1, 4000: 1}
    assert check(stream[:12] + stream[17:]) == {1000: 0}
    assert not check(stream[:6] + [packet(600, 10)])
    assert not check(stream[1:])
