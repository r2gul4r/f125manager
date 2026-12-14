from live_timing import recommendation_reason
from server import timing_radio
from voice.queries import (
    pit_reading,
    plan_call,
    quick_topic,
    requested_plan,
    tyre_condition,
)
from voice.speech import english_line


def view(lap=10, tyre="M", pit=False, **kw):
    return dict(
        cars=[{"tyre": tyre, "pit": pit}],
        player=0,
        isRace=True,
        lap=lap,
        selectedPlan="B",
        plan={"stops": [{"lap": 10, "tyre": "H"}, {"lap": 26, "tyre": "S"}]},
        **kw,
    )


def test_spoken_plan_uses_fitted_tyre_and_relative_lap():
    assert quick_topic("우리 플랜 뭐야?") == "selected"
    assert quick_topic("우리 플랜 바꿔줘") is None
    assert quick_topic("우리 플랜이 지금 페이스에 맞을까?") is None
    f = view()
    for lap, call in (
        (8, "Box in 2 laps."),
        (9, "Box next lap."),
        (10, "Box this lap."),
    ):
        f["lap"] = lap
        answer = plan_call(f)
        assert (
            answer == "Plan B. Medium to hard on lap 10, then soft on lap 26. " + call
        )
        assert english_line(answer) == answer


def test_pit_confirmation_uses_service_observations_and_branch():
    f = view(10, "H", pitComparisons=[{"lap": 10, "exitMs": 111, "tyreChanged": True}])
    assert plan_call(f) == "Plan B. Hard to soft on lap 26. Box in 16 laps."
    f["pitComparisons"] = []
    f["cars"][0].update(tyre="M")
    assert plan_call(f).endswith("Box this lap.")
    f["flag"] = "RED"
    assert plan_call(f).endswith("Race stopped.")
    f.pop("flag")
    f["pitComparisons"] = [{"lap": 10, "exitMs": 200, "tyreChanged": False}]
    f["lap"] = 11
    f["plan"]["stops"] = f["plan"]["stops"][:1]
    assert "stop lap has passed" in plan_call(f)


def test_lap_four_pit_timing_questions_and_incomplete_transcripts():
    f = view(lap=4, tyre="S")
    f.update(selectedPlan="A", plan={"stops": [{"lap": 9, "tyre": "S"}, {"lap": 18, "tyre": "H"}]})
    for question in ("When is pit in?", "When is pit stop?", "When's our next pitstop?"):
        answer = timing_radio(question, {}, f)
        assert english_line(answer) == answer == "Lap 9, in 5 laps, for softs."
    for heard in ("pit in", "please please stop"):
        assert timing_radio(heard, {}, f) == "Say again. Are you asking when we pit?"
    for other in ("How long is our pit stop?", "Pit in this lap", "When is his pit stop?"):
        assert quick_topic(other) not in ("next_stop", "clarify_stop")


def test_lap_seven_pit_answer_survives_spoken_language_check():
    f = view(lap=7, tyre="S")
    f.update(selectedPlan="C", plan={"stops": [{"lap": 11, "tyre": "S"}, {"lap": 20, "tyre": "M"}]})
    answer = timing_radio("when is the pit stop?", {}, f)
    assert english_line(answer) == answer == "Lap 11, in 4 laps, for softs."
    assert english_line(answer + " Reste en piste.") is None


def test_named_unconfirmed_plan_is_conditional():
    f = view(forecast={"plans": [{"id": "A", "stops": [{"lap": 11, "tyre": "S"}]}]})
    assert (
        plan_call(f, "A")
        == "Plan A. Medium to soft on lap 11. That would mean pitting next lap."
    )
    assert "Box this lap." in plan_call(f, "B")
    f["cars"][0]["tyre"] = None
    assert "Current tyre unknown" in plan_call(f)


def test_radio_choices_require_an_action_and_a_letter():
    for text, label in [("Set plane 8.", "A"), ("Set Plan A", "A"), ("플랜 비로 가자", "B"),
                        ("Let's go to Plan C.", "C"), ("플랜 A 선택", "A"), ("Set Alpha", "A"),
                        ("Switch from plan A to plan B", "B"), ("플랜 비에서 씨로 바꿔줘", "C"),
                        ("Set plan see", "C"), ("set plan C, set plan C", "C"),
                        ("set plan A then set plan B then set plan C", "C")]:
        assert requested_plan(text) == label
        assert english_line(f"Plan {label} confirmed.") is not None
    for text in ["Plan A", "Should I select plan A?", "Don't set plan A", "let's plan it.",
                 "Let's go to planning.", "flat, flat knee.", "Set plan A or B", "플랜 A가 뭐야?"]:
        assert requested_plan(text) is None


def test_tyre_condition_uses_set_life_and_udp_corner_order():
    assert quick_topic("tire state") == quick_topic("타이어 컨디션") == "condition"
    assert quick_topic("Give me the wear on each wheel") is None
    f = view(lap=17, tyre="S", fittedLife=5, canPlan=True, mode="race")
    f.update(plan={"stops":[]}, selectedPlan=None)
    car = f["cars"][0]
    car.update(age=3, wheelWear=[25.5828, 23.2824, 33.8790, 22.7539])
    line = timing_radio("tire state", {}, f)
    assert english_line(line) == line == (
        "Your softs are 3 laps old. The front left is highest at 34 percent. "
        "Look after this set, we expect about 5 more laps."
    )
    assert timing_radio("tyre wear", {}, f) == "Peak measured tyre wear is 33.9 percent."
    f.update(plan={"stops":[{"lap":20, "tyre":"M"}]}, selectedPlan="A")
    assert "should make our lap 20 stop" in tyre_condition(f)
    f["fittedLife"] = 3
    assert "Look after the tyres to make our lap 20 stop" in tyre_condition(f)
    f["fittedLife"] = 2
    assert "bring the stop forward" in tyre_condition(f)
    alternate = {"id":"B", "stops":[{"lap":19, "tyre":"H"}]}
    f["forecast"] = {"recommended":"B", "plans":[alternate]}
    assert "I'd take Plan B and box on lap 19." in tyre_condition(f)
    alternate["codexExpired"] = True
    assert "Plan B" not in tyre_condition(f)
    assert f["plan"]["stops"] == [{"lap":20, "tyre":"M"}]
    f["fittedLife"] = 0
    assert "estimated limit" in tyre_condition(f)
    f["lap"] = 20
    assert tyre_condition(f).endswith("Box this lap for mediums.")
    car["pit"] = True
    assert "Box" not in tyre_condition(f)
    car.update(pit=False, tyre="M", age=0)
    f.update(fittedLife=5, totalLaps=29, observedStints=[{"lap":20,"tyre":"M"}])
    assert "another stop" in tyre_condition(f)
    f["fittedLife"] = 10
    assert "go to the flag" in tyre_condition(f)
    f["fittedLife"] = None
    car.update(age=1, stintAge=True, wheelWear=[22, 22, 18, 13])
    assert tyre_condition(f) == "Your mediums are about 1 lap old. The rear left is joint highest at 22 percent."
    car.update(age=None, wheelWear=[20]*4)
    assert "All four are at 20 percent." in tyre_condition(f)
    for wear in (None, [23], [0, 0, float("nan"), 0]):
        car["wheelWear"] = wear
        assert tyre_condition(f) == "Tyre age is unavailable. Current tyre wear is unavailable."


def test_spoken_race_reports_use_observations_and_scoped_forecasts():
    f = view(weather={"rain":"Light cloud", "approximate":True,
                      "outlook":[{"minutes":10,"rain":"Heavy rain"},{"minutes":5,"rain":"Light rain"}]},
             flag="VSC", boxNowPosition=8, lapAnalysis={"chase":{"sampleLaps":0, "deltaMs":0},
                                                        "defend":{"sampleLaps":2, "deltaMs":320}})
    for question, expected in [
        ("weather update", "It's dry at the moment. We could see light rain in about 5 minutes."),
        ("track status", "Virtual safety car is in effect."),
        ("pit exit position", "We expect you to rejoin in P8 if you box now."),
        ("next stop", "Box this lap for hards."),
        ("앞차 페이스", "No comparable lap times to the car ahead yet."),
        ("뒤차 페이스", "You were 0.3 seconds a lap slower than the car behind over the last 2 comparable laps."),
    ]:
        assert timing_radio(question, {}, f) == english_line(expected) == expected
    f["cars"][0]["pit"] = True
    assert "don't have" in timing_radio("pit exit position", {}, f)
    assert "in the pits" in timing_radio("next stop", {}, f)
    assert "unavailable" in timing_radio("damage report", {}, f)
    f["damagePercent"] = {"frontLeft":0, "frontRight":0, "rearWing":0, "floor":0, "diffuser":0, "sidepod":0}
    assert timing_radio("damage report", {}, f) == "No bodywork damage showing."
    f["damagePercent"].update(frontRight=27, floor=2)
    assert timing_radio("damage report", {}, f) == "We're seeing damage on the right front wing, 27 percent."


def test_pit_qualifier_changes_the_neighbour_and_uses_the_requested_lap():
    f = view(forecast={"tyreExits":[{"position":19, "before":"BOR"}, {"position":1, "before":None}]})
    f["cars"].append({"code":"BOR", "position":18})
    f["cars"][0]["code"] = "HAM"
    raw = {"cars":[{"position":18, "name":"BORTOLETO"}]}
    assert quick_topic("Driver in front") == "ahead"
    for text in ("driver in front when we pit in", "driver in front when we box", "drive in front if I pit"):
        line = timing_radio(text, raw, f)
        assert line == english_line(line) == "If we box this lap, we expect to rejoin in P19 behind Bortoleto."
    f["plan"]["stops"][0]["lap"] = 11
    assert "in the lead" in timing_radio("driver in front when we box", raw, f)
    assert "Bortoleto" in timing_radio("driver in front if we box now", raw, f)
    f["forecast"] = None
    assert "don't have a pit exit estimate" in timing_radio("driver in front when we box", raw, f)


def test_confirmed_call_basis_ignores_unrelated_wear_and_pace():
    f = view()
    for age, wear, last in [(1, 1.5, 80000), (11, 58.5, 89000), (None, None, None)]:
        f["cars"][0].update(age=age, wheelWear=[wear]*4 if wear is not None else None, lastMs=last)
        assert plan_call(f, reason_only=True) == "It's the scheduled lap 10 stop for hards in Plan B."
    assert quick_topic("왜 지금 피트 들어가야 해?") == "pit_reason"
    assert quick_topic("마모가 얼마나 됐어? 플랜도 바꿔줘") is None


def test_explicit_measurements_use_observed_values_with_units_and_laps():
    f = view(forecast={"playerPaceLaps": [(7, 83200), (9, 83815)]})
    f["cars"][0]["wheelWear"] = [48.5, 52.75, 41, 37]
    assert pit_reading(f, "scheduleWear") == "Peak measured tyre wear is 52.8 percent."
    assert pit_reading(f, "schedulePace") == "Lap 9 was 0.615 seconds slower than lap 7."
    f["cars"][0]["wheelWear"] = None
    f["forecast"] = None
    assert "unavailable" in pit_reading(f, "scheduleWear")
    assert "No clean lap" in pit_reading(f, "schedulePace")


def test_recommendation_reports_only_the_deciding_comparison():
    a = {"id": "A", "scenarioRanks": [5]*5, "remainingMs": 110000, "lifeShortfall": 0}
    b = dict(a, id="B", remainingMs=105000, lifeShortfall=2)
    f = view(forecast={"plans":[a,b],"recommended":"A"})
    f["cars"][0]["position"] = 4
    assert recommendation_reason(f) == "Plan A. The tyres should last each stint."
    b["lifeShortfall"] = 0
    f["forecast"]["recommended"] = "B"
    assert "5.00 seconds sooner than Plan A" in recommendation_reason(f, detailed=True)
    a.update(scenarioRanks=[2]*5)
    f["forecast"]["recommended"] = "A"
    assert recommendation_reason(f) == "Plan A. We expect to finish further up the field."
    b["codexExpired"] = True
    assert "only available" in recommendation_reason(f)


def test_best_plan_speaks_one_cause_and_respects_the_requested_pair():
    plans = [{"id":label, "scenarioRanks":[5]*5, "lifeShortfall":0, "remainingMs":sum(costs),
              "timeCostsMs":dict(zip(("pit", "ageing", "pace"), costs, strict=True)),
              "stops":[{"lap":lap,"tyre":"S"} for lap in stops]}
             for label, costs, stops in [
                 ("A", (20000, 12000, 80000), [9]),
                 ("B", (20000, 15000, 80000), [10]),
                 ("C", (0, 22000, 89000), []),
             ]]
    f = view(forecast={"recommended":"C", "plans":plans})
    f["cars"][0]["position"] = 4
    for q in ("Which one is the best plan A, B, or C?", "What is your recommended plan?"):
        line = timing_radio(q, {}, f)
        assert english_line(line) == line == "Plan C. We save a pit stop."
    assert timing_radio("Is plan A better than plan B?", {}, f) == "Plan A. We lose less pace as the tyres wear."
    assert quick_topic("How much faster is Plan A than Plan B?") is None
    assert quick_topic("Set plan C") is None
