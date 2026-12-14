"""Current-lap entry estimates, physical labels and leakage controls."""

import copy
import json
import socket
import struct
from time import monotonic, sleep

import pytest
import rival_entry_scores as score
import rival_lane
from test_live_udp import packets
from test_rejoin_shadow import sample

import f125_core
import rejoin_shadow as shadow


def dry():
    raw, frame = sample()
    raw.update(sessionType=16, length=5000, weather=0)
    a, b = raw["cars"][1:]
    a.update(
        tyreDataPublic=True,
        teamKey="1",
        age=8,
        stints=[(255, 17)],
        compound=17,
        driverStatus=4,
        pitStops=0,
        distance=1200,
    )
    b.update(
        tyreDataPublic=True,
        teamKey="1",
        age=0,
        stints=[(7, 17), (255, 18)],
        compound=18,
        driverStatus=3,
        pitStops=1,
        distance=200,
    )
    return raw, frame


def test_rival_wraps_prior_without_mutating_frame_or_native_position():
    raw, frame = dry()
    original = copy.deepcopy((raw, frame))
    q = shadow.quote(raw, frame, 1200)
    assert q["entrySamples"] == [(1, 9, 240, 80, 89, 1, 0, 0)]
    assert q["prices"] == [(1, 89), (2, 70)]
    assert score.paired(q)[1] == (80, 1, 0, 0)
    assert q["base"] == 3 and (raw, frame) == original
    # Do not turn our own pit call into a signal about the competition.
    raw["cars"][0].update(
        {
            k: v
            for k, v in raw["cars"][2].items()
            if k not in ("name", "slot", "position")
        }
    )
    raw["cars"][2]["teamKey"] = "4"
    assert shadow.quote(raw, frame, 1200)["prices"][0] == (1, 80)


@pytest.mark.parametrize(
    "extra",
    [
        {"weather": 3},
        {"weather": 6},
        {"weatherOutlook": [(5, 4, 90)]},
        {"yellow": True},
        {"safety": 1},
        {"safety": 2},
        {"sessionType": 19},
        {"sessionType": 15, "raceKind": None},
    ],
)
def test_no_normal_dry_prior_when_rules_or_weather_change(extra):
    raw, frame = dry()
    raw.update(extra)
    raw["rejoinExposure"] = (441, 0, 9, raw["safety"], 18777, 6)
    assert shadow.quote(raw, frame, 1300)["prices"] == [(1, 80), (2, 70)]


@pytest.mark.parametrize(
    "extra",
    [
        {"driverStatus": 2},
        {"tyreDataPublic": False},
        {"teamKey": None},
        {"pit": True},
        {"lap": 8},
        {"neutralStops": [8]},
        {"exceptionalStops": [8]},
        {"servePenalty": True},
        {"invalid": True},
        {"stints": [(7, 16), (255, 18)]},
        {"stints": [(7, 17)]},
        {"pitStops": 0},
    ],
)
def test_unsupported_teammate_does_not_create_signal(extra):
    raw, frame = dry()
    raw["cars"][2].update(extra)
    assert shadow.quote(raw, frame, 1200)["prices"][0] == (1, 80)


def test_later_stints_require_matching_stop_index_and_start_lap():
    raw, frame = dry()
    a, b = raw["cars"][1:]
    a.update(pitStops=1, age=4, stints=[(3, 16), (255, 17)])
    b.update(pitStops=2, stints=[(3, 16), (7, 17), (255, 18)])
    assert shadow.quote(raw, frame, 1200)["prices"][0] == (1, 89)
    b.update(stints=[(1, 16), (7, 17), (255, 18)])
    assert shadow.quote(raw, frame, 1200)["prices"][0] == (1, 80)


def test_per_driver_clock_no_exposure_and_source_reset():
    raw, frame = dry()
    raw["cars"][1].update(lap=8, distance=0)
    frame["forecast"]["rivals"]["LEF"]["driverLap"] = 8
    observer = shadow.Observer(None)

    def send(t, distance, epoch=1, recording="rec"):
        raw["cars"][1]["distance"] = distance
        raw.update(
            timingFrame=t,
            rejoinExposure=(t, 0, 9, 0, 22000, 0),
            epoch=epoch,
            recordingId=recording,
        )
        frame.update(session=f"74/{epoch}", strategyTick=t)
        observer.observe(raw, frame, "replay", t * 400)
        return observer.replay[-1]

    first = send(1, 0)
    assert first["prices"] == [] and first["entrySamples"][0][1:5] == (8, 0, 80, 80)
    assert "entrySamples" not in send(2, 3300)
    assert send(3, 3400)["entrySamples"][0][2] == 680
    assert "entrySamples" not in send(4, 3500)
    assert "entrySamples" in send(1, 100, 2)
    assert "entrySamples" in send(1, 100, 2, "other")
    assert len(observer.replay) == 6


@pytest.mark.parametrize(
    ("probs", "expected"),
    [([0, 0, 98], 0), ([4, 24, 96], 14), ([4], 4), ([20, 12], 20)],
)
def test_lone_teammate_cannot_invent_a_pit_window(probs, expected):
    raw, frame = dry()
    frame["forecast"]["rivals"]["LEF"]["probability"] = probs
    assert shadow.quote(raw, frame, 1200)["prices"][0] == (1, expected)


@pytest.mark.parametrize("year", [2025, 2026])
@pytest.mark.parametrize("kind", ["normal", "repair", "penalty", "private"])
def test_udp_observed_exceptions_are_private_and_rewindable(year, kind):
    receiver = f125_core.UdpReceiver("127.0.0.1", 0)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:

            def send(data):
                sock.sendto(data, ("127.0.0.1", receiver.port))

            def at(tick):
                end = monotonic() + 4
                while monotonic() < end:
                    state = receiver.snapshot()
                    if (
                        state.get("timingFrame") == tick
                        and len(state.get("cars", ())) >= 2
                    ):
                        return next(c for c in state["cars"] if c["slot"] == 0)
                    sleep(0.005)
                pytest.fail(f"Missing timing packet {tick}")

            def step(tick, inside, wing, uid=123):
                wire = packets(year, uid=uid, frame=tick)
                if kind == "private" and tick <= 24:
                    wire[1][154] = 1
                    wire[4][30 + (42 if year == 2026 else 39)] = 0
                for k in (1, 4, 7):
                    send(wire[k])
                damage = bytearray(1133 if year == 2026 else 1041)
                damage[:29] = wire[2][:29]
                damage[6] = 10
                damage[29 + 28] = wing
                send(damage)
                packet = wire[2]
                packet[29 + 34] = 2 if inside else 0
                packet[29 + 46] = int(inside)
                packet[29 + 51] = int(inside and kind == "penalty")
                send(packet)
                return at(tick)

            assert "exceptionalStops" not in step(20, False, 30)
            step(21, False, 30)
            step(22, True, 30)
            step(23, True, 0 if kind in ("repair", "private") else 30)
            car = step(24, False, 0 if kind in ("repair", "private") else 30)
            expected = [7] if kind in ("penalty", "repair") else []
            assert list(car.get("exceptionalStops", ())) == expected
            # Revealing private telemetry later cannot disclose earlier damage.
            assert list(step(25, False, 0).get("exceptionalStops", ())) == expected
            flash = bytearray(45)
            flash[:29] = packets(year, frame=26)[2][:29]
            flash[6] = 3
            flash[29:33] = b"FLBK"
            struct.pack_into("<I", flash, 33, 21)
            send(flash)
            assert "exceptionalStops" not in step(27, False, 30)
            assert "exceptionalStops" not in step(28, False, 30, uid=124)
    finally:
        receiver.close()


def suspension():
    raw, frame = dry()
    raw.update(events=[(385, "RDFL", 255, 7)], timingFrame=390)
    car = raw["cars"][1]
    car.update(
        lap=7,
        age=6,
        tyreSets=[(17, 11, False, 11, 0, True), (18, 0, True, 12, 0, False)],
    )
    state = shadow.RivalRestarts()
    assert not state.update(raw, "replay")
    raw.update(events=[(430, "LGOT", 255, 9), *raw["events"]], timingFrame=441)
    car.update(
        lap=9,
        age=0,
        compound=18,
        pitStops=1,
        stints=[(255, 18)],
        tyreSets=[(17, 11, False, 11, 0, False), (18, 0, True, 12, 0, True)],
    )
    return raw, frame, state


@pytest.mark.parametrize(
    "change",
    [
        "same_set",
        "same_tyre",
        "no_visit",
        "no_lights",
        "late_packet",
        "in_lane",
        "private",
        "new_uid",
        "new_occupant",
        "no_flag",
        "reconnect",
    ],
)
def test_restart_rejects_unproven_or_replaced_driver(change):
    raw, _, state = suspension()
    car = raw["cars"][1]
    if change == "same_set":
        car["tyreSets"] = [(18, 0, True, 12, 0, True)]
    elif change == "same_tyre":
        car.update(
            compound=17,
            stints=[(255, 17)],
            tyreSets=[(17, 11, False, 11, 0, False), (17, 0, True, 12, 0, True)],
        )
    elif change == "no_visit":
        car.update(pitStops=0)
    elif change == "no_lights":
        raw["events"] = raw["events"][1:]
    elif change == "late_packet":
        car["stints"] = [(255, 17)]
    elif change == "in_lane":
        car.update(pit=True)
    elif change == "private":
        car.update(tyreDataPublic=False)
    elif change == "new_uid":
        raw.update(uid="another")
    elif change == "new_occupant":
        car.update(name="another")
    elif change == "no_flag":
        state = shadow.RivalRestarts()
    else:
        raw.update(recordingId="another")
    assert not state.update(raw, "replay")


def test_restart_raw_unchanged_and_retained_only_after_evidence():
    raw, _, state = suspension()
    snapshot = copy.deepcopy(raw)
    confirmed = state.update(raw, "replay")
    assert list(confirmed) == [1] and raw == snapshot
    change = confirmed[1][0]
    assert (change["before"], change["after"], change["tick"]) == (17, 18, 441)
    raw.update(epoch=2, events=[], rewindLimits=[(1, 450)], timingFrame=460)
    assert state.update(raw, "replay") == confirmed
    raw["cars"][1]["stints"] = [(8, 17), (255, 18)]
    assert state.update(raw, "replay") == {}
    raw["cars"][1]["stints"] = [(255, 18)]
    raw.update(epoch=3, rewindLimits=[(1, 450), (451, 431)], timingFrame=461)
    assert not state.update(raw, "replay")


def test_no_restart_signal_leaks_into_player_or_scores_after_event(monkeypatch):
    raw, frame, state = suspension()

    def probe(source, rows, me, *args, restart_probe, **kwargs):
        assert restart_probe == {"LEF"}
        assert me["slot"] == 0
        assert rows[1]["stints"] == [(255, 18)]
        return {
            "rivals": {
                "LEF": dict(frame["forecast"]["rivals"]["LEF"], probability=[7, 15, 22])
            }
        }, None

    monkeypatch.setattr(shadow, "forecast", probe)
    observer = shadow.Observer(None)
    observer.restarts = state
    original = copy.deepcopy((raw, frame))
    observer.observe(raw, frame, "replay", 1200)
    assert (raw, frame) == original
    [q] = observer.replay
    assert q["prices"] == [(1, 7), (2, 70)] and q["entryRestarts"][0]["player"] == 1
    assert score.paired(q)[1] == (80, 8, 0, 0)
    run, lanes = run_samples()
    run["rejoinShadow"] = [q]
    [item] = score.samples(run, lanes, set())
    assert item["flags"] == 8 and item["pct"] == 7
    q["entryRestarts"][0]["tick"] += 1
    with pytest.raises(ValueError, match="timely evidence"):
        list(score.samples(run, lanes, set()))


def test_entry_only_drops_obligation_but_keeps_physical_stop_risk():
    from test_rival_engine import obs

    field = [("RIV", 0, "M", 7, 90000, []), ("ME", 1300, "M", 7, 89900, [])]
    stock = [("H", 200, 17), ("M", 0, 10)]
    evidence = {
        "code": "RIV",
        "lap": 8,
        "age": 7,
        "done": 1,
        "minimum": 0,
        "previous": None,
        "peers": [],
        "wear": 28.0,
        "patterns": [],
    }

    def simulate(remaining, wear, private=False, entry_only=True):
        return f125_core.race_forecast(
            field,
            1,
            (8, 14),
            (0, False, False),
            20000,
            [],
            ([], stock, [("RIV", remaining)], None),
            ([(c, stock, 0, False, False, None, []) for c, *_ in field], None),
            mandatory_changes=["ME"],
            rival_inputs=[evidence],
            rival_measurements=[wear],
            private_tyres=["RIV"] if private else [],
            entry_only=entry_only,
        )

    normal = simulate(15, obs(2, 18))
    assert normal.keys() == {"rivals"}
    assert (
        normal["rivals"]["RIV"]["probability"]
        == simulate(15, obs(2, 18), entry_only=False)["rivals"]["RIV"]["probability"]
    )
    assert normal["rivals"]["RIV"]["probability"][0] == 0
    assert simulate(1, obs(8, 72))["rivals"]["RIV"]["probability"][0] > 0
    assert not simulate(1, obs(8, 72), private=True)["rivals"]


def test_malformed_native_field():
    driver = {
        "slot": 0,
        "team": "1",
        "lap": 9,
        "age": 8,
        "stops": 0,
        "compound": 17,
        "stints": [(255, 17)],
        "excluded": [],
        "within_three": 80,
        "price": 40,
        "wear_life": None,
    }
    for rows in [[driver, driver], [dict(driver, slot=24)], [dict(driver, price=101)]]:
        with pytest.raises(ValueError):
            f125_core.rival_entry_probabilities(rows, 25, True)
    assert not f125_core.rival_entry_probabilities([dict(driver, stints=[])], 25, True)


def tile(t, lap=3, pit=0, stops=0, result=2, timer=0, reset=False):
    return t, t // 10, reset, tuple([i] for i in (lap, pit, stops, result, timer))


def test_lane_labels_need_direct_observation_not_a_future_pit_lap():
    def record(*timeline):
        return rival_lane.labels(1, [tile(100), *timeline])[0]

    assert record(tile(120, pit=1)) == []
    assert record(tile(120, pit=1), tile(150, pit=2)) == [(100, 150, 3, 10, 15, 1)]
    assert record(tile(120, timer=1)) == [(100, 120, 3, 10, 12, 1)]
    assert record(tile(120, lap=4)) == [(100, 120, 3, 10, 12, 0)]
    assert not record(tile(120, lap=5))
    assert not record(tile(120, lap=4, stops=1))
    assert not record(tile(120, result=4))
    assert not record(tile(120, lap=4, reset=True))
    assert not record(tile(120, lap=4, pit=2))
    assert not record(tile(120, lap=4, timer=1))


@pytest.mark.parametrize("fmt,slots", [(2025, 22), (2026, 24)])
def test_raw_packets_pause_gap_and_flashback(monkeypatch, tmp_path, fmt, slots):
    data = bytearray(b"F125RAW1")

    def write(at, clock, tick, overall, lap, pit):
        buf = bytearray(rival_lane.WIRE[fmt][2])
        rival_lane.HEADER.pack_into(buf, 0, fmt, 1, 2, 456)
        rival_lane.CLOCK.pack_into(buf, 15, clock, tick, overall)
        last = 29 + (slots - 1) * 57
        buf[last + 33 : last + 36] = bytes((lap, pit, 0))
        buf[last + 45] = 2
        data.extend(rival_lane.RECORD.pack(at, len(buf)) + buf)

    write(100, 1, 10, 10, 1, 0)
    write(200, 6, 60, 60, 2, 0)  # lost time
    write(300, 7, 70, 70, 3, 0)
    write(310, 5, 50, 50, 3, 2)  # late packet
    write(400, 6.2, 62, 80, 2, 0)  # rewind
    write(500, 6.6, 66, 84, 2, 2)
    monkeypatch.setattr(rival_lane, "chunk_bytes", lambda _: data)
    stream = rival_lane.frames(tmp_path, {"format": fmt, "uid": "456", "chunks": 1})
    lanes = rival_lane.labels(slots, stream)
    assert not any(lanes[:-1])
    assert lanes[-1] == [(200, 300, 2, 60, 70, 0), (400, 500, 2, 62, 66, 1)]


def run_samples():
    raw, frame = dry()
    q = shadow.quote(raw, frame, 1200)
    run = {"id": "a", "uid": "1", "track": 12, "rejoinShadow": [q], "finalEpoch": 1}
    return run, [[], [(800, 1500, 9, 401, 460, 1)], []]


def test_never_use_a_prediction_published_after_entry_or_on_an_erased_branch():
    run, lanes = run_samples()
    q = run["rejoinShadow"][0]
    assert score.outcome(run, lanes, q, 1, 9) == ("observed", 1, 1500)
    assert (
        score.outcome(run, lanes, dict(q, issuedT=1500), 1, 9)[0] == "late_publication"
    )
    assert score.outcome(run, lanes, dict(q, t=1500), 1, 9)[0] == "unobserved_endpoints"
    assert (
        score.outcome(run, lanes, dict(q, tick=400), 1, 9)[0] == "unobserved_endpoints"
    )
    run.update(finalEpoch=2, rewindLimits=[[2, 450]])
    assert score.outcome(run, lanes, q, 1, 9)[0] == "rewound_event"
    assert score.outcome(run, lanes, dict(q, tick=455), 1, 9)[0] == "rewound"


def test_prevent_reconnect_selection_and_denominator_drift(tmp_path):
    run, lanes = run_samples()
    q = run["rejoinShadow"][0]
    seen = set()
    first = list(score.samples(run, lanes, seen))
    assert first[0]["entered"] == 1
    assert not list(score.samples(dict(run, id="b"), lanes, seen))
    q["entrySamples"] = [(1, 9, 800, 80, 89, 1, 0, 0)]
    late = list(score.samples(run, lanes, seen))
    assert [r["sample"] for r in late] == ["late"]
    unknown = list(score.samples(run, [[], [], []], set()))
    metrics = score.report(tmp_path / "eval", first + late + unknown, [], {})[
        "brierBySession"
    ]["first"]
    assert metrics["all"]["rows"] == 1 and metrics["all"]["entries"] == 1
    assert metrics["all"]["base"] == 0.04 and metrics["all"]["trial"] == 0.0121
    assert metrics["all"]["excluded"] == {"unobserved_endpoints": 1}
    q["entrySamples"] = [(1, 9, 800, 80, 85, 1, 0, 0)]
    with pytest.raises(ValueError, match="Inconsistent field"):
        list(score.samples(run, lanes, set()))


def test_check_prior_parity_and_reject_wrong_slot_or_unjustified_direction():
    new, _ = run_samples()
    old = copy.deepcopy(new)
    q = old["rejoinShadow"][0]
    q.update(prices=[(1, 80), (2, 70)])
    assert score.align(old, new)["changed"] == 1
    q.update(prices=[(1, 89), (2, 70)])
    with pytest.raises(ValueError, match="prior"):
        score.align(old, new)
    with pytest.raises(ValueError, match="change list"):
        score.paired(dict(q, entryChanges=[(3, 70, 1, 0, 0)]))
    with pytest.raises(ValueError, match="evidence"):
        score.paired(dict(q, entryChanges=[(1, 80, 4, 0, 0)]))


def test_live_uses_saved_odds_and_independent_post_race_labels(tmp_path, monkeypatch):
    run, lanes = run_samples()
    folder = tmp_path / "a"
    folder.mkdir()
    (folder / "manifest.json").write_bytes(b"{}")
    monkeypatch.setattr(
        rival_lane,
        "read_recording",
        lambda _: {"manifest": score.sha256(b"{}").hexdigest(), "slots": lanes},
    )
    score.prospective(
        tmp_path, [run], tmp_path / "result", {"model": "a", "scorer": "b"}
    )
    result = json.loads((tmp_path / "result/summary.json").read_bytes())
    assert result["use"] == "prospective"
    assert result["brierBySession"]["first"]["all"]["trial"] == 0.0121
