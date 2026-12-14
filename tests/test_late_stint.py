import io
from types import SimpleNamespace

import pytest

import f125_core
from live_timing import late_stint_call
from server import timing_radio
from voice_control import Microphone


def forecast(gap=6000, loss=20000, delta=-800, samples=None, life=12, serviced=True, outlook=(), fraction=1):
    clean = [(6, 71000), (7, 71400), (8, 72200)] if samples is None else samples
    entries = [("LEA", 0, "M", 7, 71500, []), ("ME", 10000, "H", 9, 72200, clean),
               ("RIV", 10000+gap, "H", 9, 71600, []), ("NEXT", 22000, "M", 9, 71700, [])]
    stock = [("S", delta, life)]
    observed = [(row[0], stock if row[0]=="ME" else [], 0, False, False, None, []) for row in entries]
    return f125_core.race_forecast(entries, 1, (26, 30), (0, False, False), loss, [],
                                   (list(outlook), stock, [(row[0], 10) for row in entries], None),
                                   (observed, None), serviced=serviced, late_context=(fraction, "RIV"))


def test_stay_defends_more_places_and_radio_explains_both_paths():
    result = forecast()
    call = result["lateStint"]
    assert (call["action"], call["catchLaps"], call["stayFinish"]) == ("stay", 3, 3)
    assert (call["rejoin"], call["passes"], call["boxFinish"]) == (4, 0, 4)
    assert result["plans"][0]["stops"] == []
    call["speech"] = late_stint_call(call)
    frame = {"forecast":result, "player":0, "cars":[{"position":2}]}
    for question in ("should i box", "is the car behind catching me", "why pit now"):
        assert timing_radio(question, {}, frame) == call["speech"]


def test_box_to_repass_and_already_under_pressure():
    result = forecast(loss=10000, delta=-4000)
    call = result["lateStint"]
    assert (call["action"], call["rejoin"], call["passes"], call["boxFinish"]) == ("box", 3, 1, 2)
    assert result["plans"][1]["stops"] == [(26,"S")]
    assert forecast(gap=900)["lateStint"]["catchLaps"] == 0
    assert forecast(gap=15000)["lateStint"]["catchLaps"] is None
    assert forecast(samples=[(5,70500),(6,70700),(7,72100),(8,72000)])["lateStint"]["paceFadeMs"] == 0


@pytest.mark.parametrize("params", [
    {"samples":[]}, {"samples":[(5,70000),(7,71500),(8,72200)]},
    {"samples":[(6,70000),(7,75000),(8,70500)]}, {"serviced":False},
    {"outlook":[(28,1)]}, {"life":2}, {"fraction":-1},
])
def test_missing_evidence_or_unsuitable_stints_keep_regular_forecast(params):
    assert "lateStint" not in forecast(**params)


def test_voice_call_is_not_repeated_by_another_socket_or_on_the_next_lap(tmp_path):
    mic = Microphone(8765, tmp_path)
    mic.process = SimpleNamespace(stdin=io.StringIO())
    mic.status = "ready"
    call = {"action":"stay", "tyre":"S", "speech":"Stay out."}
    assert mic.announce_late("race/1","H",26,call)
    mic.status = "ready"
    assert not mic.announce_late("race/1","H",26,call)
    assert not mic.announce_late("race/1","H",27,call)
    assert mic.announce_late("race/1","H",27,{**call,"action":"box","speech":"Box this lap."})
    assert len(mic.process.stdin.getvalue().splitlines()) == 2
