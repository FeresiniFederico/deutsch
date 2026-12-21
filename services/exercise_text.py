"""Deterministic cleanup of generated daily-exercise text.

Federico (2026-12-16): Gemini's reply must contain ONLY and
EXCLUSIVELY the text to translate -- no headers, no
introduction. The prompt says so; this stripper is the safety
net for the replies that still open with "Ecco l'esercizio:",
a markdown heading, or a code fence. It only removes known
header/intro lines at the very start (and a wrapping code
fence); the exercise itself -- including the parenthetical
German equivalents -- is never touched.
"""
import re

_HEADER_PATTERNS = [
    # Markdown / plain headings naming the exercise.
    r"#{1,6}\s+.*",
    r"\*\*[^*]*(esercizio|exercise|testo da tradurre|"
    r"traduzione|aufgabe)[^*]*\*\*:?",
    # "Ecco ..." introductions (Italian/English/German).
    r"(ecco|here is|here's|hier ist)\b.*",
    # Label lines: "Esercizio:", "Testo da tradurre:", ...
    r"(esercizio( del giorno| di traduzione)?|exercise|"
    r"testo( da tradurre| in italiano)?|traduzione|"
    r"aufgabe|übersetzung)\s*:.*",
    # Greetings / teacher preambles on their own line.
    r"(ciao|buongiorno|buonasera|hello|hi|hallo)\b[^.!?]*[.!:]?",
    r"(certo|volentieri|of course|sure|gerne)[.!:]?",
]
_HEADER_RE = [
    re.compile(rf"^\s*{pat}\s*$", re.IGNORECASE)
    for pat in _HEADER_PATTERNS
]


def clean_exercise_text(reply: str) -> str:
    """Strips leading headers/introductions from an exercise.

    Removes a wrapping ``` fence and any run of known
    header/intro lines (blank lines between them included).
    A first line that is actual exercise text -- even one
    containing a colon or parentheses -- is kept verbatim.
    """
    text = (reply or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text).strip()
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        if any(rx.match(line) for rx in _HEADER_RE):
            i += 1
            continue
        break
    cleaned = "\n".join(lines[i:]).strip()
    # Never return empty when the model did send something:
    # an over-eager strip must not lose the exercise.
    return cleaned or text


# -- Structured reply parsing + language validation ---------------
# The traduzione prompt asks for JSON only
# ({"italian_text": ..., "used_words": [...]}). Parsing is
# tolerant: a plain-text Italian reply is still accepted, but a
# reply that is clearly German, or that glosses only a few
# words, is rejected so the caller can retry once instead of
# sending the student a German text to "translate" into
# German, or an Italian text missing the German equivalents
# after its nouns, verbs and adjectives (Federico,
# 2026-12-20 and 2026-12-21).

import json as _json

_ITALIAN_STOPWORDS = frozenset(
    "il lo la i gli le un uno una di a da in con su per tra fra "
    "e o ma che non si è sono era erano ha hanno aveva come "
    "anche più molto poco quando dove perché questo questa "
    "quello quella mio suo loro noi voi io tu lui lei nel "
    "nella dei delle del della al alla dal dalla sul sulla "
    "dopo prima poi già ancora sempre ogni altro altra".split()
)
_GERMAN_STOPWORDS = frozenset(
    "der die das den dem des ein eine einen einem einer und "
    "oder aber ist sind war waren hat haben hatte als auch "
    "nicht sich es er sie wir ihr ich du man von zu mit auf "
    "für im am vom zum zur bei nach vor über unter durch "
    "wenn weil dass da so noch schon sehr mehr wie wo wer "
    "mein sein ihre dieser diese einem keine kein".split()
)
_PAREN_RE = re.compile(r"\([^)]*\)")
_WORD_RE = re.compile(r"[a-zàèéìòùäöüß']+")


def parse_exercise_reply(reply: str) -> str:
    """Exercise text from a structured (JSON) or plain reply.

    Returns "" when the reply carries no usable text (empty,
    or JSON without a non-empty ``italian_text``).
    """
    text = (reply or "").strip()
    if not text:
        return ""
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            data = _json.loads(text[start:end + 1])
        except ValueError:
            data = None
        if isinstance(data, dict):
            italian = data.get("italian_text")
            return italian.strip() if isinstance(italian, str) else ""
    return clean_exercise_text(text)


def is_probably_german(text: str) -> bool:
    """True when the text reads as German, not Italian.

    Parenthetical German equivalents (allowed for new words)
    are ignored. Stopword counts only: a clearly German
    paragraph has several German function words and more of
    them than Italian ones; short/neutral text passes.
    """
    body = _PAREN_RE.sub(" ", (text or "").casefold())
    words = _WORD_RE.findall(body)
    italian = sum(w in _ITALIAN_STOPWORDS for w in words)
    german = sum(w in _GERMAN_STOPWORDS for w in words)
    return german >= 3 and german > italian


# A fully glossed exercise has a parenthetical German
# equivalent after every noun, verb and adjective. Those
# content words are roughly half the words of a natural
# Italian paragraph (the rest are articles, pronouns,
# prepositions, conjunctions and adverbs), so requiring
# glosses for at least 30% of the Italian words accepts a
# properly glossed text with margin, while rejecting the
# regression shape -- a handful of glosses in a 5-6 sentence
# text, a ratio under 10%. It is a density check, not proof
# that every single content word is glossed: a text that
# glosses most nouns but skips several verbs can still pass.
MIN_GLOSS_RATIO = 0.30


def has_enough_german_glosses(text: str) -> bool:
    """True when parenthetical glosses are dense enough.

    Counts non-empty parenthetical groups against the Italian
    words outside parentheses. Empty text never passes.
    """
    text = text or ""
    glosses = sum(
        1 for group in _PAREN_RE.findall(text)
        if _WORD_RE.search(group.casefold())
    )
    italian_words = _WORD_RE.findall(
        _PAREN_RE.sub(" ", text.casefold()))
    if not italian_words or not glosses:
        return False
    return glosses / len(italian_words) >= MIN_GLOSS_RATIO
