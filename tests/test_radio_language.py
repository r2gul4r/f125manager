import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gp_advisor import spoken_reply
from voice.speech import FALLBACK, english_line


@pytest.mark.parametrize("line", [
    "지금 피트로 들어와.", "앞차는 Lawson, 1.2 seconds ahead.",
    "Entrez aux stands au prochain tour.", "La pista esta seca.",
    "Stay out. Bonjour.", "次の周にピットに入って。", "\t..",
])
def test_non_english_stays_out_of_speaker(line):
    assert english_line(line) is None


@pytest.mark.parametrize("line", [
    "Copy.", "P11 on exit.", "Waiting for live telemetry.", FALLBACK,
    "Unable to verify that request. No plans changed.", "Radio link unavailable. Try again.",
    "Box this lap. Your tyres are worn.",
])
def test_english_skips_rewrite(line):
    thread = SimpleNamespace(run=AsyncMock())
    assert asyncio.run(spoken_reply(thread, line, None, None)) == line
    thread.run.assert_not_called()


@pytest.mark.parametrize("translation,expected", [
    ("Box on lap 12 for hard tyres.", "Box on lap 12 for hard tyres."),
    ("12랩에 들어와.", FALLBACK), ("Rentre aux stands.", FALLBACK),
])
def test_rewrite_only_speech_and_check_again(translation, expected):
    result = SimpleNamespace(error=None, final_response=json.dumps({"speech":translation}))
    thread = SimpleNamespace(run=AsyncMock(return_value=result))
    assert asyncio.run(spoken_reply(thread, "12랩에 하드로 교체해.", None, None)) == expected
    assert thread.run.await_count == 1
    assert thread.run.await_args.kwargs["output_schema"]["required"] == ["speech"]
