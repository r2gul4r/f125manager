"""Rival evidence, race clocks, forecast distributions and actual use by the planner."""

import json

import f125_core
import rival_history
from live_timing import rival_evidence, rival_measurements


def simulate(
    *,
    remaining=12,
    done=0,
    minimum=0,
    lap=8,
    peers=(),
    safety=False,
    mandatory=True,
    wet=False,
    private=False,
    stock=None,
    measured=None,
):
    sets = (
        stock
        if stock is not None
        else [("H", 200, 17), ("M", 0, 10), ("S", -300, 7), ("I", 3400, 20)]
    )
    field = [("RIV", 0, "M", 7, 90000, []), ("ME", 1300, "M", 7, 89900, [])]
    inputs = [(code, sets, 0, False, False, None, []) for code, *_ in field]
    evidence = {
        "code": "RIV",
        "lap": lap,
        "age": 7,
        "done": done,
        "minimum": minimum,
        "previous": None,
        "peers": peers,
        "wear": 28.0,
        "patterns": [],
    }
    raw = f125_core.race_forecast(
        field,
        1,
        (8, 24),
        (0, False, safety),
        20000,
        [],
        ([(10, 1)] if wet else [], sets, [("RIV", remaining)], None),
        (inputs, None),
        accepted_stops=[(12, "H")],
        mandatory_changes=["RIV", "ME"] if mandatory else [],
        rival_inputs=[] if private else [evidence],
        rival_measurements=[measured] if measured else None,
    )
    json.dumps(raw, allow_nan=False)
    return raw


def obs(rate, wear=35, n=4):
    return {
        "code": "RIV",
        "phase": 0.1,
        "lag": 0,
        "visible": 13,
        "switched": 0,
        "caution": False,
        "traffic": False,
        "wheels": [wear, 24.0, 24.0, 24.0],
        "changes": [[rate, 1.0, 2.0, 2.0]] * n,
    }


def test_same_age_different_wheel_rates_and_existing_wear_change_the_distribution():
    def prediction(data):
        return simulate(measured=data)["rivals"]["RIV"]

    cool = prediction(obs(2))
    hot = prediction(obs(7))
    used = prediction(obs(2, 62))
    assert cool["nextPitLap"] > hot["nextPitLap"]
    assert hot["probability"][2] > cool["probability"][2]
    assert used["trend"]["wearLife"] < cool["trend"]["wearLife"]
    assert used["nextPitLap"] < cool["nextPitLap"]
    assert hot["window"][1] - hot["window"][0] < cool["window"][1] - cool["window"][0]
    assert 0 < hot["windowMass"] <= 100
    exhausted = prediction(obs(8, 68))
    assert exhausted["window"] == (8, 8)
    assert exhausted["probability"][0] == 100
    # A spike is included in absolute wear, without extrapolating it every lap.
    sample = obs(2)
    sample["changes"] = [[15.0, 1.0, 2.0, 2.0], *sample["changes"][:3]]
    assert prediction(sample)["trend"]["wearPerLap"] == 2
    assert prediction(obs(2, n=2))["trend"]["wearLife"] is None


def test_physical_life_does_not_unilaterally_extend_the_service_window():
    # The car could drive much longer, but its planned service window has
    # only two laps remaining and a compound change is mandatory.
    result = simulate(remaining=2, measured=obs(1, 20))["rivals"]["RIV"]
    assert result["trend"]["wearLife"] > 10
    assert result["nextPitLap"] <= 9
    assert result["window"][1] <= 9


def test_neutral_stop_counts_as_a_visit_but_not_the_green_stint_prior():
    me = {"code": "ME"}
    car = {
        "code": "ONE",
        "compound": 17,
        "lap": 15,
        "age": 2,
        "pitStops": 2,
        "stints": [(5, 17), (11, 17), (255, 17)],
        "neutralStops": [12],
    }
    other = {"code": "TWO", "compound": 17, "lap": 15, "age": 14, "stints": [(255, 17)]}
    first, second = rival_evidence({}, [me, car, other], me, [], 0)
    assert first["done"] == 2 and first["previous"] is None
    assert second["peers"] == [(6, False, True)]
    car["neutralStops"] = [6]
    first, second = rival_evidence({}, [me, car, other], me, [], 0)
    assert first["previous"] == 6 and second["peers"] == [(6, False, False)]


def test_public_driver_and_timing_line_filter():
    me = {"code": "ME"}
    common = {
        "position": 2,
        "lap": 8,
        "age": 1,
        "pitStops": 1,
        "stints": [(4, 16), (255, 17)],
        "distance": 2000,
        "compound": 17,
        "wheelWear": [30] * 4,
    }
    one = {**common, "code": "ONE"}
    hidden = {**common, "code": "HID", "tyreDataPublic": False}
    fields = rival_evidence({}, [me, one, hidden], me, [], 0)
    assert len(fields) == 1 and fields[0]["previous"] == 5
    data = rival_measurements(
        {"length": 4000}, [one, hidden], fields, {1: 0, 2: 350}, 0
    )
    assert len(data) == 1 and data[0]["traffic"] and data[0]["lag"] == 1
    assert data[0]["wheels"] is None and fields[0]["wear"] is None
    assert data[0]["phase"] == 0.5
    one["age"] = 7
    assert rival_measurements({}, [one], fields, {}, 0)[0]["lag"] == 0


def test_distribution_and_current_lap_alignment():
    row = simulate(lap=7)["rivals"]["RIV"]
    assert row["driverLap"] == 7
    assert (
        0
        <= row["probability"][0]
        <= row["probability"][1]
        <= row["probability"][2]
        <= 100
    )
    assert row["nextLapProbability"] == dict(row["pitByLap"]).get(8, 0)
    assert row["expectedStops"] == len(row["projectedStops"])
    assert 99 <= sum(p for _, p in row["stopProbabilities"]) <= 101
    assert row["window"][0] <= row["nextPitLap"] <= row["window"][1]
    assert row["window"][1] - row["window"][0] <= 8


def test_obligations_weather_and_completed_count():
    assert simulate(minimum=2)["rivals"]["RIV"]["expectedStops"] >= 2
    stays = simulate(done=1, remaining=25, mandatory=False, stock=[("H", 3000, 20)])[
        "rivals"
    ]["RIV"]
    assert stays["expectedStops"] == 1 and stays["nextPitLap"] is None
    assert stays["noMoreStops"] > 50
    wet = simulate(wet=True)["rivals"]["RIV"]
    assert wet["projectedStops"][0][1] == "I" and wet["nextPitLap"] <= 10
    assert simulate(remaining=1)["rivals"]["RIV"]["probability"][0] == 100


def test_field_stints_change_player_rank_projection():
    early = simulate(peers=[(7, False, True)] * 12)
    late = simulate(peers=[(18, False, True)] * 12)
    assert early["rivals"]["RIV"]["nextPitLap"] < late["rivals"]["RIV"]["nextPitLap"]
    assert (
        early["rivals"]["RIV"]["projectedStops"]
        != late["rivals"]["RIV"]["projectedStops"]
    )
    assert early["rankBoundaries"] != late["rankBoundaries"]
    assert (
        simulate(safety=True)["rivals"]["RIV"]["probability"][0]
        >= simulate()["rivals"]["RIV"]["probability"][0]
    )


def test_exclude_private_and_unfinished_peer_stints():
    me = {"code": "ME"}
    one = {
        "code": "ONE",
        "teamKey": "X",
        "compound": 17,
        "lap": 8,
        "age": 7,
        "stints": [(255, 17)],
    }
    two = {**one, "code": "TWO", "stints": [(5, 17), (255, 17)], "pitStops": 1}
    hidden = {**two, "code": "HID", "stints": [(3, 17), (255, 17)]}
    entries = rival_evidence({}, [me, one, two, hidden], me, ["HID"], 0)
    assert len(entries) == 2 and entries[0]["peers"] == [(6, True, True)]
    assert not entries[1]["peers"]


def test_old_stints_only_from_matching_completed_prior_weekend(tmp_path):
    raw = {
        "format": 2026,
        "strategyRules": [13, 79],
        "seasonLink": 123,
        "weekendLink": 2,
        "length": 5000,
        "totalLaps": 30,
        "sessionLength": 6,
        "sessionType": 15,
        "track": 4,
        "uid": "123",
        "player": 0,
        "cars": [
            {
                "slot": i,
                "stints": [(11, 17), (255, 18)],
                "pitStops": 1,
                "lap": 30,
                "result": 3,
            }
            for i in range(4)
        ],
    }
    rival_history.record(tmp_path, raw, 1000)
    nxt = {**raw, "weekendLink": 3, "uid": "124"}
    assert not rival_history.load(tmp_path, raw, 2000)
    assert not rival_history.load(tmp_path, nxt, 999)
    assert rival_history.load(tmp_path, nxt, 2000)[17, 0][0][1] == 0.4
    for key, value in [
        ("seasonLink", 789),
        ("sessionLength", 5),
        ("totalLaps", 10),
        ("weekendLink", 2),
    ]:
        assert not rival_history.load(tmp_path, {**nxt, key: value}, 2000)
