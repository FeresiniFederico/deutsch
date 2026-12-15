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
