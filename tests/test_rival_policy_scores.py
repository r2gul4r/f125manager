"""Scoring guardrails for forecasts with uncertain stop counts."""

import csv

import pytest
from rival_policy_scores import adjacent_control, compare_actors, paired_metrics
from strategy_evaluation import count_loss, table


def test_count_loss_scores_the_whole_distribution_and_keeps_unseen_outcomes():
    assert count_loss({"total": 1, "countProb": [(1, 100)]}) == 0
    assert count_loss({"total": 2, "countProb": [(1, 100)]}) == 2
    assert count_loss({"total": 2, "countProb": [(1, 40), (2, 60)]}) == pytest.approx(
        0.32
    )
    assert count_loss(
        {"total": 2, "countProb": [(1, 33), (2, 33), (3, 33)]}
    ) == pytest.approx(2 / 3)
    for case in ([(1, 0)], [(1, 50), (1, 50)], [(1, 89)], [(1, -1), (2, 101)]):
        with pytest.raises(ValueError):
            count_loss({"total": 1, "countProb": case})


def test_unfinished_rival_can_confirm_timing_but_not_total_stops():
    row = {
        "lap": 6,
        "uid": "A",
        "total": None,
        "actual": 8,
        "at": 8,
        "prob": [0, 80, 90],
        "noMore": 0,
    }
    result = paired_metrics([(row, row)])
    assert result["countLoss"]["rows"] == 0
    assert result["allHitPct"]["rows"] == 0
    assert result["exactPct"]["trial"] == 100


def test_adjacent_control_preserves_cardinality_and_flag():
    assert adjacent_control([15, 11, 15, 11, 18, None], 9) == {14, 15, 16, None}
    assert adjacent_control([None, 10, None, 10, 14, None], 9) == {10, 11, None}
    assert adjacent_control([12, 12, 12, 12, 12, 12], 9) == {12}
    assert adjacent_control([12, 12, 10, 10, 14, 12], 9) == {11, 12, 13}


def test_projected_gap_can_change_only_on_a_matched_observation(tmp_path):
    base, trial, out = tmp_path / "base", tmp_path / "trial", tmp_path / "pairs.csv"
    for folder in base, trial:
        (folder / "rejoin/reaction").mkdir(parents=True)
    actor = {
        "id": "test",
        "entryMs": 274005,
        "horizonMs": 0,
        "slot": 10,
        "track": 3,
        "uid": "same",
        "status": "scored",
        "ageMs": 5,
        "actual": 12,
        "action": "later",
        "epoch": 5,
        "tick": 12199,
        "prior": [],
        "tyre": 16,
        "lap": 2,
        "gapMs": 1021,
        "paths": [12] * 6,
    }
    table(base / "rejoin/reaction/actors.csv", [actor])
    path = trial / "rejoin/reaction/actors.csv"
    trial_actor = dict(actor, gapMs=1516)
    table(path, [trial_actor])
    result = compare_actors(base, trial, out)
    assert result["common"] == result["changedProjectedGap"] == 1
    assert result["0"]["baseExact"] == result["0"]["trialExact"] == 1
    with out.open(encoding="utf-8-sig", newline="") as f:
        pair = next(csv.DictReader(f))
    assert (pair["baseProjectedGapMs"], pair["trialProjectedGapMs"]) == ("1021", "1516")
    for mismatch in (
        {"tick": 12200},
        {"epoch": 4},
        {"prior": [[1, 17]]},
        {"tyre": 17},
        {"actual": 13},
        {"ageMs": 7},
    ):
        table(path, [{**trial_actor, **mismatch}])
        with pytest.raises(ValueError, match="Mismatched actor"):
            compare_actors(base, trial, out)
