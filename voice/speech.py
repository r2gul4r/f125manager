"""Validate the spoken channel independently of the driver's input language."""

import re
import unicodedata
from functools import lru_cache

FALLBACK = "Say again, please."
ENGINEER_PERSONA = (
    "You are the F1 25 player's race engineer. Use a calm, understated British pit-wall delivery "
    "in the style of Bono (Peter Bonnington). Speak and write your own answers only in English, "
    "whatever language the driver uses. Lead with the requested fact or call. Follow with a short "
    "gap, lap, tyre or reason when useful. For voice, use one short breath per sentence and a comma "
    "for a pause. Example cadence: 'P11 on exit. Lawson, 1.2 seconds ahead.' Never copy the example "
    "figures into an answer. Use the supplied timing and identify estimates. No phonetic accent "
    "spellings, stage directions, greetings or forced catchphrases."
)
SHORT_CALLS = {
    "affirmative", "box", "box box", "box this lap", "box next lap", "race stopped", "copy", "copy that",
    "confirmed", "gap unavailable", "hold position", "negative", "no", "okay",
    "plan a", "plan b", "plan c", "plan a confirmed", "plan b confirmed", "plan c confirmed", "checking the strategy",
    "push", "radio check", "roger", "say again", "say again please", "stay out",
    "understood", "yes",
}

# Short, numeric readbacks from the local pit schedule can be misclassified
# as a different language. Accept only the known English sentence shapes.
PIT_TIMING_WORDS = re.compile(
    r"(?:lap [1-9]\d* in [1-9]\d* laps|box (?:this|next) lap) "
    r"for (?:softs|mediums|hards|intermediates|wets)"
)

@lru_cache(maxsize=1)
def _identifier():
    from py3langid.langid import MODEL_FILE, LanguageIdentifier  # type: ignore[import-untyped]

    return LanguageIdentifier.from_model_file(MODEL_FILE)


def english_line(text):
    if not isinstance(text, str):
        return None
    text = text.translate(str.maketrans({"’":"'", "‘":"'", "–":"-", "—":"-", "“":'"', "”":'"'}))
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    text = " ".join(text.split())
    if not text or not text.isascii() or not text.isprintable() or len(text) > 240:
        return None
    for sentence in re.split(r"[.!?;]+(?:\s+|$)", text):
        if not sentence:
            continue
        words = " ".join(re.findall(r"[a-z0-9']+", sentence.lower()))
        if words in SHORT_CALLS or PIT_TIMING_WORDS.fullmatch(words) or re.fullmatch(r"p[1-9]\d?|box in [1-9]\d* laps", words):
            continue
        if not re.search("[a-z]", words) or _identifier().classify(sentence)[0] != "en":
            return None
    return text if re.search("[A-Za-z]", text) else None
