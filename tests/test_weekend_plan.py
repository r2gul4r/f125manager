import asyncio

from test_practice_programmes import raw

import server
from grid_menu import MenuEvidence
from practice_sim import meeting
from race_strategy import RacePlanStore
from weekend_plan import WeekendPlans


def test_fp_to_qualifying_to_grid_carries_only_this_weekends_observations(
    tmp_path, monkeypatch
):
    store = RacePlanStore(tmp_path).programmes
    plans = WeekendPlans(store)
    fp = raw(length=5798, accepted=10, ageMs=0)
    allocation = [
        (5, 16, 0, False, 5),
        (8, 16, 0, False, 7),
        (10, 17, 0, False, 6),
        (11, 17, 0, False, 15),
        (12, 18, 0, False, 15),
    ]
    fp["cars"][0]["weekendTyreSets"] = allocation
    plans.observe(fp)
    assert plans.preview(fp, 20000) is None
    lap = {
        "start": {"weather": 0, "compound": 17, "age": 1, "set": 10},
        "used": True,
        "ms": 81000,
        "deltaWear": [3] * 4,
        "fuelKg": 1.1,
    }
    store.record(
        meeting(fp), "42", 1, 0, {"session": "42", "laps": [lap], "source": "ddu"}
    )
    observed = plans.preview(fp, 20000)
    assert observed["total"] == 27 and observed["fuel"]["kg"] == 30.8
    assert observed["segments"] and [
        s["slot"] for s in observed["preview"]["sets"]
    ] == [6, 11, 12, 13]
    q = {**fp, "sessionType": 8, "uid": "55", "totalLaps": 3}
    q["cars"][0]["weekendTyreSets"] = [(5, 16, 8, True, 5), *allocation[1:]]
    plans.observe(q)
    plans = WeekendPlans(store)
    after = plans.preview(q, 20000, 30, soft_wear=10)
    assert (
        after["preview"]["sets"][0]["wear"] == 8
        and after["preview"]["sets"][0]["modelWear"] == 18
    )
    assert after["total"] == 30 and after["fuel"]["kg"] == 34.1
    restored = plans.preview({}, 20000, detached=True)
    assert (
        restored["preview"]["sets"][0]["wear"] == 8 and restored["preview"]["detached"]
    )
    assert plans.preview({**q, "seasonLink": 999}, 20000) is None
    grid = {**fp, "uid": "91", "sessionType": 15, "cars": []}
    menu = MenuEvidence(27, 0, "race", ((("S", 9), ("M", 18)),), (("H",),))
    own = plans.preview(grid, 20000, 27, menu=menu)
    assert "H" in {s["tyre"] for s in own["segments"]}
    assert own["segments"][-1]["end"] == 27
    for name, value in {
        "weekend_plans": plans,
        "grid_lock": asyncio.Lock(),
        "radio_snapshot": None,
        "pit_ms": 20000,
    }.items():
        monkeypatch.setattr(server.app.state, name, value, raising=False)
    monkeypatch.setattr(server, "native_snapshot", lambda: q)
    result = asyncio.run(server.ddu_tyre_life())
    assert result["phase"] == "weekend" and result["chart"]["total"] == 27
