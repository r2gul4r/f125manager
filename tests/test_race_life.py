from live_timing import compound_change_due, ddu_strategy_phase, live_frame, race_kind
from race_life import project, race_context


def practice():
    return {
        0: {
            "kgPerLap": 1.438706398,
            "tyres": {
                "M": {
                    "paceMs": 100000,
                    "wearPct": 6.69,
                    "medianAge": 4,
                    "trendMs": -200,
                    "pairs": 1,
                }
            }
        }
    }


def test_grid_with_session_only_and_explicit_start():
    raw = race_context(
        {
            "sessionIdentity": (78, 10, 11, 29, 15),
            "gridRaceDistance": 25,
            "gridWeather": 0,
            "gridStart": "M",
        }
    )
    chart = project(raw, None, practice(), 20000)
    a, b = chart["segments"]
    assert a["tyre"] == "M" and b["tyre"] == "H"
    assert a["end"] == b["start"] and b["end"] == 25
    assert a["points"][-1][1] == round(100 - 6.69 * a["end"], 1)
    assert b["points"][0][1] == 100
    assert all(95000 < p[2] < 110000 for s in (a, b) for p in s["points"])
    assert chart["fuel"] == {"kg": 37.4, "reserveLaps": 1}
    assert chart["durationMs"] == sum(p[2] for s in (a, b) for p in s["points"][1:]) + 20000


def test_accepted_stops_used_sets_and_current_wear_take_priority():
    car = {
        "slot": 0,
        "compound": 17,
        "age": 6,
        "lap": 7,
        "wheelWear": [42, 44, 48, 46],
        "result": 2,
        "distance": 500,
        "completedWear": [[5] * 4] * 3,
        "history": [],
        "tyreSets": [(17, 45, True, 9, 0, True), (18, 12, True, 10, 0, False)],
    }
    raw = {
        "sessionType": 15,
        "totalLaps": 20,
        "weather": 0,
        "cars": [car],
        "player": 0,
        "length": 1000,
    }
    frame = {"mode": "race", "acceptedStops": [{"lap": 9, "tyre": "H"}]}
    a, b = project(raw, frame, practice(), 20000)["segments"]
    assert a["points"][0][:2] == [6.5, 55] and a["points"][-1][:2] == [9, 42.5]
    assert b["points"][0][:2] == [9, 88]
    frame["acceptedStops"] = []
    chart = project(raw, frame, practice(), 20000)
    assert len(chart["segments"]) == 1
    assert chart["fuel"]["kg"] == round(14.5 * practice()[0]["kgPerLap"], 1)
    pts = chart["segments"][0]["points"]
    assert chart["durationMs"] == round(pts[1][2] / 2 + sum(p[2] for p in pts[2:]))


def test_missing_pace_is_a_gap_and_game_forecasts_do_not_change_curve():
    raw = {"sessionType": 15, "totalLaps": 25, "weather": 0}
    chart = project(raw, None, {}, 20000)
    assert all(p[2] is None for s in chart["segments"] for p in s["points"])
    assert chart["fuel"] is None and chart["durationMs"] is None
    assert chart == project(
        {**raw, "gamePitWindow": [3, 4], "grid": {"segments": ["wrong"]}},
        None,
        {},
        20000,
    )
    assert project({}, None, practice(), 20000) is None


def test_ddu_phases_and_red_flag_pit_projection():
    car = {"slot":0, "lap":7, "pit":True, "flag":4, "result":2, "compound":17, "age":3}
    raw = {"sessionType":15,"totalLaps":25,"weather":0,"player":0,"cars":[car]}
    stops = {"mode":"race","acceptedStops":[{"lap":12,"tyre":"H"}]}
    assert ddu_strategy_phase(raw) == "red"
    chart = project(raw, stops, practice(), 20000)
    assert not chart["onGrid"] and chart["segments"][0]["start"] == 6
    assert ddu_strategy_phase({**raw,"spectating":True}) is None
    assert ddu_strategy_phase({**raw,"sessionType":1}) is None
    assert ddu_strategy_phase({**raw,"cars":[{**car,"result":3}]}) is None
    car["flag"] = 0
    for safety in (0,1,2,3):
        assert ddu_strategy_phase({**raw,"safety":safety}) is None
    red = (10,"RDFL",255,7,[])
    assert ddu_strategy_phase({**raw,"events":[red]}) == "red"
    assert ddu_strategy_phase({**raw,"events":[(20,"LGOT",255,9,[]),red]}) is None
    moving = {**car,"lap":9,"speed":90,"currentMs":2500}
    assert ddu_strategy_phase({**raw,"cars":[moving],"events":[red],"safety":1}) is None
    assert ddu_strategy_phase({**raw,"cars":[],"gridRaceDistance":25}) == "grid"


def test_las_vegas_recorded_red_flag_restart():
    from pathlib import Path

    import pytest

    import f125_core

    directory = Path(__file__).resolve().parents[1] / "data/recordings/1794984853910028-d6e27a03e0531774"
    if not (directory / "manifest.json").is_file():
        pytest.skip("Las Vegas recording is local")
    reader = f125_core.Replay(directory)
    for ms, expected in [(6000,"grid"),(12000,None),(230000,None),(236000,"red"),
                         (290000,"red"),(294000,"red"),(296000,None)]:
        assert ddu_strategy_phase(reader.advance(ms)) == expected


def test_session_code_15_is_not_a_race_distance_or_a_mandatory_stop():
    raw = {"sessionType":15,"totalLaps":9,"length":5891,"track":7,"sessionLength":6,
           "weather":0,"strategyRules":(13,79,0,1,100,1)}
    soft = {"compound":16,"stints":[(255,16)]}
    assert race_kind(raw) == "sprint" and not compound_change_due(raw,soft)
    gp = {**raw,"totalLaps":26}
    assert race_kind(gp) == "race" and compound_change_due(gp,soft)
    assert race_kind({**raw,"raceKind":"race","sessionLength":0}) == "race"
    assert race_kind({**raw,"raceKind":"sprint","sessionLength":0}) == "sprint"
    assert race_kind({**raw,"sessionLength":0}) is None
    assert not compound_change_due({**raw,"raceKind":"race"},soft)


def test_scaled_gp_overrun_and_unknown_or_conflicting_distances():
    raw = {"sessionType":15, "length":4525, "track":19, "weather":0, "strategyRules":(13,)}
    for length, laps in ((4,18), (6,36)):
        session = dict(raw,sessionLength=length,totalLaps=laps)
        assert race_kind(session) == "race"
        assert compound_change_due(session, {"compound":17,"stints":[(255,17)]})
        assert race_kind(dict(session,raceKind="sprint")) is None
    # Geometry and preset drive the rule, not the circuit ID.
    assert race_kind(dict(raw, track=3, length=5000, sessionLength=6, totalLaps=33)) == "race"
    assert race_kind(dict(raw, sessionLength=6,totalLaps=11)) == "sprint"
    for n in (13, 18, 32, 38):
        assert race_kind(dict(raw,sessionLength=6,totalLaps=n)) is None
    assert race_kind(dict(raw,sessionLength=4,totalLaps=18,originalDistance=36)) is None


def test_silverstone_grid_rules_without_practice_or_an_identified_session():
    raw = {"sessionType": 15, "totalLaps": 26, "weather": 0}
    gp = project({**raw, "raceKind": "race"}, None, {}, 20000)
    sprint = project({**raw, "raceKind": "sprint"}, None, {}, 20000)
    assert [(s["tyre"], s["end"]) for s in gp["segments"]] == [("M", 14), ("S", 26)]
    assert [(s["tyre"], s["end"]) for s in sprint["segments"]] == [("H", 26)]
    for chart in (gp, sprint, project({**raw, "weather": 3, "totalLaps": 12}, None, {}, 20000),
                  project({**raw, "totalLaps": 5}, None, {}, 20000)):
        assert "sprintAlternative" not in chart
    for frame in ({"mode": "grid", "acceptedStops": []},
                  {"mode": "grid", "preRace": {"plans": [{"start": "M", "stops": []}]}}):
        chart = project({**raw, "gridStart": "H"}, frame, {}, 20000)
        first, second = chart["segments"]
        assert first["tyre"] == "H" and second["tyre"] in ("S", "M")
        assert 0 < first["end"] == second["start"] < second["end"] == 26
        assert chart["sprintAlternative"] == {"start": "H", "stops": []}


def test_silverstone_sprint_saved_laps_and_recommendations():
    from pathlib import Path

    import pytest

    import f125_core

    directory = Path(__file__).resolve().parents[1] / "data/recordings/1796720651148661-cdeadae1d1408264"
    if not (directory / "manifest.json").is_file():
        pytest.skip("Silverstone sprint recording is local")
    reader = f125_core.Replay(directory)
    for ms, lap in ((260500,1),(668000,6),(757000,7),(847000,8)):
        raw = reader.advance(ms)
        frame = live_frame(raw, pit_ms=reader.pit_loss_ms,directions=True,automatic=True)
        assert (raw["sessionType"],frame["totalLaps"],frame["sessionName"],frame["lap"]) == (15,9,"Sprint",lap)
        fc = frame["forecast"]
        assert next(p["stops"] for p in fc["plans"] if p["id"] == fc["recommended"]) == []


def test_weekend_qualifying_order_is_scoped_to_race_start(tmp_path):
    import json
    import sqlite3

    from race_strategy import RacePlanStore, gp_key

    store = RacePlanStore(tmp_path)
    raw = {"format":2026,"uid":"12","track":7,"sessionType":15,"seasonLink":3,"weekendLink":4}
    gp = gp_key(raw, False)
    with sqlite3.connect(store.path) as db:
        for stamp,uid,key,name in [(100,11,gp,"Sprint qualifying"),(150,21,gp+"0","Qualifying"),
                                   (200,12,gp,"Sprint"),(300,13,gp,"Qualifying")]:
            (tmp_path / f"{stamp*1000}-{uid:016x}").mkdir()
            db.execute("INSERT INTO sessions VALUES(?,?,?)",(key,str(uid),json.dumps({"sessionName":name})))
    assert store.preceding_grid_kind(raw,400) == "sprint"
    assert store.preceding_grid_kind({**raw,"uid":"14"},400) == "race"

def test_grid_stock_mandatory_sets_and_start_fuel():
    raw = {"sessionType":15, "raceKind":"race", "totalLaps":12, "weather":0, "track":5,
           "strategyRules":(0,), "player":0, "cars":[{"slot":0,"lap":0,"compound":17,"age":4,
           "fuelKg":21, "fuelMarginLaps":2, "tyreSets":[(17,20,True,2,0,True),
           (17,0,True,12,0,False),(18,0,True,12,0,False)]}]}
    chart = project(raw,None,{},20000)
    assert len(chart["segments"]) == 3 and chart["segments"][0]["end"] <= 2
    assert len({s["tyre"] for s in chart["segments"]}) == 2
    assert chart["fuel"]["kg"] == 19.5 and chart["fuelSource"] == "Car fuel estimate"
    sprint = project({**raw,"raceKind":"sprint","gridStart":"H"}, None, {}, 20000)
    assert len(sprint["segments"]) == 1

    raw["cars"][0]["tyreSets"] = [(17,20,True,2,0,True)]
    incomplete = project(raw,None,{},20000)
    assert incomplete["segments"] == [] and incomplete["fuel"]["kg"] == 19.5
