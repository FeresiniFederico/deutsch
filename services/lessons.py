"""Deterministic lesson exercise engine (migration 0017).

Pure logic, no AI, no DB, no Telegram: payload validation, display
shuffle, text normalization and answer checking for the five exercise
types stored in ``lesson_exercises.payload`` (JSON). The handler
(``handlers/lessons.py``) renders; storage persists sessions/progress.
"""
import json
import random
import re
import unicodedata

EXERCISE_TYPES = (
    "multiple_choice", "article", "fill_blank",
    "conjugation", "translation",
)
CHOICE_TYPES = ("multiple_choice", "article")
TEXT_TYPES = ("fill_blank", "conjugation", "translation")


class LessonPayloadError(ValueError):
    """Stored exercise payload is malformed (visible failure)."""


def parse_payload(exercise: dict) -> dict:
    """Returns validated payload dict for one exercise row.

    ``exercise`` carries ``exercise_type`` and ``payload`` (dict or
    JSON string). Raises LessonPayloadError on anything malformed so
    the caller can fail visibly instead of hanging.
    """
    etype = str(exercise.get("exercise_type") or "")
    payload = exercise.get("payload")
    if etype == "ordering":
        # Legacy rows not yet reseeded: ordering taps cost one
        # backend call per word, so serve the same sentence as a
        # typed translation instead of click buttons.
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError as e:
                raise LessonPayloadError(
                    f"payload is not JSON: {e}") from e
        tokens = (payload or {}).get("tokens") \
            if isinstance(payload, dict) else None
        if (not isinstance(tokens, list) or len(tokens) < 2
                or not all(isinstance(t, str) and t.strip()
                           for t in tokens)):
            raise LessonPayloadError(
                "ordering needs >=2 non-empty string tokens")
        exercise["exercise_type"] = "translation"
        return {"accepted": [" ".join(tokens)]}
    if etype not in EXERCISE_TYPES:
        raise LessonPayloadError(f"unknown exercise_type {etype!r}")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError as e:
            raise LessonPayloadError(f"payload is not JSON: {e}") from e
    if not isinstance(payload, dict):
        raise LessonPayloadError("payload must be a JSON object")
    validate_payload(etype, payload)
    return payload


def validate_payload(etype: str, payload: dict) -> None:
    """Validates one payload; raises LessonPayloadError."""
    if etype not in EXERCISE_TYPES:
        raise LessonPayloadError(f"unknown exercise_type {etype!r}")
    if not isinstance(payload, dict):
        raise LessonPayloadError("payload must be a JSON object")
    if etype in CHOICE_TYPES:
        options = payload.get("options")
        if etype == "article" and not options:
            options = ["der", "die", "das"]
            payload["options"] = options
        if (not isinstance(options, list) or len(options) < 2
                or not all(isinstance(o, str) and o.strip()
                           for o in options)):
            raise LessonPayloadError(
                f"{etype} needs >=2 non-empty string options")
        correct = payload.get("correct_index")
        if not isinstance(correct, int) or not 0 <= correct < len(options):
            raise LessonPayloadError(
                f"{etype} correct_index out of range")
        feedback = payload.get("feedback_wrong")
        if feedback is not None and (
                not isinstance(feedback, list)
                or len(feedback) != len(options)
                or not all(isinstance(f, str) for f in feedback)):
            raise LessonPayloadError(
                "feedback_wrong must be one string per option")
    elif etype in TEXT_TYPES:
        accepted = payload.get("accepted")
        if (not isinstance(accepted, list) or not accepted
                or not all(isinstance(a, str) and a.strip()
                           for a in accepted)):
            raise LessonPayloadError(
                f"{etype} needs a non-empty accepted list")


def shuffled_indices(session_id, exercise_id, count: int) -> list[int]:
    """Deterministic display order for options.

    Seeded by session+exercise so both instances render identically
    and a redo (new session) reshuffles.
    """
    rng = random.Random(f"lesson:{session_id}:{exercise_id}")
    order = list(range(count))
    rng.shuffle(order)
    return order


_UMLAUT_FOLD = (
    ("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"),
)


def normalize_text(text: str, *, case_sensitive: bool = False) -> str:
    """Normalization for typed answers.

    Trim, collapse whitespace, strip trailing punctuation, fold
    umlaut transliterations (ä<->ae etc. so phone keyboards without
    umlauts are not punished), casefold unless case_sensitive.
    No fuzzy matching: deterministic means deterministic.
    """
    value = unicodedata.normalize("NFC", str(text or ""))
    value = " ".join(value.split())
    value = value.rstrip(" .!?")
    if not case_sensitive:
        value = value.casefold()
    for umlaut, folded in _UMLAUT_FOLD:
        value = value.replace(umlaut, folded)
        value = value.replace(umlaut.upper(), folded)
    return value


def check_choice(payload: dict, display_index: int,
                 order: list[int]) -> bool:
    """True when the tapped display position is the correct option."""
    if not 0 <= display_index < len(order):
        return False
    return order[display_index] == payload["correct_index"]


def check_text(payload: dict, answer: str) -> bool:
    case_sensitive = bool(payload.get("case_sensitive"))
    given = normalize_text(answer, case_sensitive=case_sensitive)
    return any(
        given == normalize_text(a, case_sensitive=case_sensitive)
        for a in payload["accepted"]
    )



def correct_answer_text(etype: str, payload: dict) -> str:
    """Human-readable correct answer for feedback."""
    if etype in CHOICE_TYPES:
        return payload["options"][payload["correct_index"]]
    if etype in TEXT_TYPES:
        return payload["accepted"][0]
    return ""


def validate_seed(data: dict) -> list[str]:
    """Validates seed document; returns list of error strings.

    Seed shape: {"levels": {"A2": {"chapters": [...]}}} or
    {"chapters": [...]} with level_code per chapter. Positions use
    the 10-step gap convention (10, 20, 30...) so new chapters or
    exercises can be inserted between existing ones (15, 25...)
    without renumbering; any positive unique position is accepted.
    """
    errors: list[str] = []
    chapters = []
    if isinstance(data, dict) and isinstance(data.get("levels"), dict):
        for level, block in data["levels"].items():
            for chapter in (block or {}).get("chapters", []):
                chapters.append((level, chapter))
    elif isinstance(data, dict) and isinstance(data.get("chapters"), list):
        chapters = [(c.get("level_code"), c) for c in data["chapters"]]
    else:
        return ["seed must have 'levels' or 'chapters'"]
    seen_chapters = set()
    seen_positions = set()
    for level, chapter in chapters:
        where = f"{level}/{chapter.get('slug', '?')}"
        if not level or not chapter.get("slug"):
            errors.append(f"{where}: level and slug required")
            continue
        if (level, chapter["slug"]) in seen_chapters:
            errors.append(f"{where}: duplicate chapter slug")
        seen_chapters.add((level, chapter["slug"]))
        position = chapter.get("position")
        if not isinstance(position, int) or position <= 0:
            errors.append(f"{where}: position must be positive int")
        elif (level, position) in seen_positions:
            errors.append(f"{where}: duplicate position {position}")
        seen_positions.add((level, position))
        if not str(chapter.get("title_it") or "").strip():
            errors.append(f"{where}: title_it required")
        if not str(chapter.get("content") or "").strip():
            errors.append(f"{where}: content required")
        exercises = chapter.get("exercises", [])
        seen_ex = set()
        seen_ex_pos = set()
        for exercise in exercises:
            ewhere = f"{where}/{exercise.get('slug', '?')}"
            if not exercise.get("slug"):
                errors.append(f"{ewhere}: slug required")
                continue
            if exercise["slug"] in seen_ex:
                errors.append(f"{ewhere}: duplicate exercise slug")
            seen_ex.add(exercise["slug"])
            epos = exercise.get("position")
            if not isinstance(epos, int) or epos <= 0:
                errors.append(f"{ewhere}: position must be positive int")
            elif epos in seen_ex_pos:
                errors.append(f"{ewhere}: duplicate position {epos}")
            seen_ex_pos.add(epos)
            if not str(exercise.get("prompt") or "").strip():
                errors.append(f"{ewhere}: prompt required")
            try:
                validate_payload(
                    exercise.get("exercise_type"),
                    dict(exercise.get("payload") or {}),
                )
            except LessonPayloadError as e:
                errors.append(f"{ewhere}: {e}")
    return errors


def seed_chapters(data: dict) -> list[dict]:
    """Flattens seed document to chapter dicts with level_code."""
    out = []
    if isinstance(data.get("levels"), dict):
        for level, block in data["levels"].items():
            for chapter in (block or {}).get("chapters", []):
                out.append({**chapter, "level_code": level})
    else:
        out = list(data.get("chapters", []))
    return out
