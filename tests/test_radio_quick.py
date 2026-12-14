import io
import wave

from voice.queries import quick_topic, spoken_traffic_question
from voice.traffic_audio import clip_id, clip_pcm, quick_audio
from voice.transcription import TurnTranscription


def test_whole_traffic_call_can_be_repaired_without_dropping_a_pit_qualifier():
    assert quick_topic(spoken_traffic_question("driver in behind,")) == "behind"
    assert quick_topic(spoken_traffic_question("driver in front of me.")) == "ahead"
    assert quick_topic(spoken_traffic_question("drive in front when we box")) == "exit_ahead"
    extended = "driver in behind when we pit"
    assert spoken_traffic_question(extended) == extended


def test_live_gap_audio_uses_current_name_direction_and_value(tmp_path):
    phrases = {"Stroll is ahead.": 10, "Bottas is behind.": 20, "Gap ahead.": 30,
               "One point eight seconds.": 80, "Zero point four seconds.": 40,
               "Twenty": 2, "Twelve": 12, "Point four seconds.": 4}
    for text, marker in phrases.items():
        with wave.open(str(tmp_path / (clip_id(text) + ".wav")), "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", ""))
            wav.writeframes(bytes([marker, 0]) * 240)
    for line, markers in (("Stroll, 1.8 seconds ahead.", (10, 80)),
                          ("Bottas, 0.4 seconds behind.", (20, 40)),
                          ("The car ahead is 0.4 seconds away.", (30, 40)),
                          ("Stroll, 21.8 seconds ahead.", (10, 2, 80)),
                          ("Bottas, 12.4 seconds behind.", (20, 12, 4))):
        with wave.open(io.BytesIO(quick_audio(tmp_path, line))) as wav:
            assert wav.readframes(wav.getnframes()) == b"".join(bytes([marker, 0]) * 240 for marker in markers)
    for line in ("Unknown, 1.8 seconds ahead.", "Stroll, 100.1 seconds ahead.",
                 "Stroll, 1.8 seconds behind.", "After the stop, predicted behind Stroll."):
        assert quick_audio(tmp_path, line) is None


def test_preview_is_reused_only_for_the_final_speech():
    calls = []
    def decode(audio):
        calls.append(audio)
        return audio

    for resumes in (False, True):
        calls.clear()
        turn = TurnTranscription(decode)
        try:
            turn.preview("driver in front", 1.)
            turn.preview("driver in front", 1.)
            final = "driver in front when we pit" if resumes else "driver in front"
            assert turn.finish(final, 2. if resumes else 1.)[0] == final
            assert calls == (["driver in front", final] if resumes else [final])
        finally:
            turn.close()


def test_cached_clip_drops_long_outer_silence_and_keeps_internal_pauses(tmp_path):
    word = bytes([100, 0]) * 2400
    phrase = word + bytes(9600) + word
    with wave.open(str(tmp_path / (clip_id("test") + ".wav")), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", ""))
        wav.writeframes(bytes(48000) + phrase + bytes(240000))
    assert clip_pcm(tmp_path, "test") == bytes(840 * 2) + phrase + bytes(1920 * 2)
