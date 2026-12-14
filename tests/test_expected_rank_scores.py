"""Offline scoring must not credit unexecuted, later or duplicate decisions."""

from expected_rank_scores import common_prices, first_prices, movement
from strategy_resample import relabel


def replay_row(at=100):
    return {
        "id": "r",
        "uid": "one",
        "track": 0,
        "lapStats": [
            {
                "epoch": 1,
                "lap": 4,
                "t": at,
                "held": True,
                "auto": True,
                "available": True,
                "rank": 6,
                "strategy": [{"lap": 12, "tyre": "M"}],
            }
        ],
        "commits": [],
        "finalEpoch": 1,
    }


def change():
    row = replay_row()
    row.update(
        commits=[
            {
                "epoch": 1,
                "t": 100,
                "lap": 4,
                "revision": 2,
                "stops": [],
                "reason": "position_gain",
            }
        ],
        review={"changes": [{"revision": 2}]},
        rankBooks=[
            {
                "epoch": 1,
                "tick": 123,
                "t": 100,
                "lap": 4,
                "prices": {"finish": [4.125, 1], "12M": [4.75, 0]},
            }
        ],
    )
    return row


def test_counterfactual_only_at_matching_time_with_active_plan():
    old, new = replay_row(), change()
    (pair,) = common_prices(old, new)
    assert pair["basis"] == "simulation_only" and pair["estimatedGain"] == 0.625
    assert not list(common_prices(replay_row(101), new))
    new["review"]["changes"] = []
    assert not list(common_prices(old, new))


def test_rewound_or_unpriced_decision_cannot_be_credited():
    old, new = replay_row(), change()
    new["finalEpoch"] = 2
    new["rewindLimits"] = [[1, 122]]
    assert not list(common_prices(old, new))
    new["rewindLimits"] = [[1, 124]]
    new["rankBooks"][0]["prices"].pop("12M")
    (pair,) = common_prices(old, new)
    assert pair["base"] is None and pair["estimatedGain"] is None
    assert list(first_prices([pair, dict(pair, estimatedGain=3)])) == [pair]


def test_race_equal_weight_and_losses_are_included():
    first = {"uid": "one", "holdRank": 6, "attackRank": 3}
    second = {"uid": "two", "holdRank": 2, "attackRank": 4}
    report = movement([first, first, first, second])
    assert report["groups"] == 2 and report["rows"] == 4
    assert report["expectedGain"] == 0.5
    assert report["better"] == report["worse"] == 1


def test_shadow_relabel_preserves_original_observations():
    raw = ([("ME", 1300, "M", 5, 89_000, [])], {"code": "ME", "peers": {"RIV"}})
    shadow = relabel(raw, {"ME": "a", "RIV": "b"})
    assert shadow == ([("a", 1300, "M", 5, 89_000, [])], {"code": "a", "peers": {"b"}})
    assert raw[1]["code"] == "ME" and raw[1]["peers"] == {"RIV"}
