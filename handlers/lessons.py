"""Lesson chapters with deterministic exercises (migration 0017).

Flow: /lezioni lists the chapters of the user's CEFR level as
buttons (✅ on completed); tapping one opens the lesson content
with an Exercises button; exercises start in a separate message
below so the lesson stays visible while answering; a run is a
server-side attempt session
over the chapter's stored exercises, corrected deterministically
(no AI). All correct -> green check; otherwise a redo button
restarts the set. All chapters are open from the beginning: no
unlocking, free jumping between topics.
"""
import json
import logging
import re
import threading

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from services.lessons import (
    CHOICE_TYPES,
    TEXT_TYPES,
    LessonPayloadError,
    check_choice,
    check_ordering,
    check_text,
    correct_answer_text,
    parse_payload,
    shuffled_indices,
)
from prompts.templates import Prompts
from services.storage import LessonsUnavailableError
from services.warnings import record_warning_if_needed

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "lesson:"

UNAVAILABLE_TEXT = (
    "📚 Le lezioni non sono ancora disponibili. "
    "Riprova più tardi!"
)
STALE_TEXT = "Sessione scaduta, riapri il capitolo con /lezioni."


def _markup(rows) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    for row in rows:
        markup.row(*(
            InlineKeyboardButton(text, callback_data=data)
            for text, data in row
        ))
    return markup


def _level(storage, chat_id) -> str:
    try:
        return (storage.get_user_level(chat_id) or "A1").upper()
    except Exception:
        return "A1"


def chapter_list_rows(chapters: list[dict]):
    """Button rows: ✅ prefix on completed chapters."""
    rows = []
    for chapter in chapters:
        check = "✅ " if chapter.get("completed") else ""
        rows.append([(
            f"{check}Capitolo {chapter['position'] // 10}: "
            f"{chapter['title_it']}",
            f"{CALLBACK_PREFIX}ch:{chapter['chapter_id']}",
        )])
    return rows


def send_lesson_list(bot, storage, chat_id, message_id=None) -> bool:
    """Chapter list for the user's level. Never silent."""
    level = _level(storage, chat_id)
    try:
        chapters = storage.list_lesson_chapters(chat_id, level)
    except LessonsUnavailableError:
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return False
    except Exception as e:
        logger.warning("Lesson list failed for %s: %s", chat_id, e)
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return False
    if not chapters:
        bot.send_message(
            chat_id,
            f"📚 Nessun capitolo disponibile per il livello {level} "
            "al momento. Puoi cambiare livello con /livello.",
        )
        return True
    text = (
        f"📚 Lezioni {level}\n\n"
        "Scegli un capitolo: sono tutti aperti, puoi saltare "
        "da un argomento all'altro. ✅ = completato."
    )
    markup = _markup(chapter_list_rows(chapters))
    if message_id:
        try:
            bot.edit_message_text(
                text, chat_id, message_id, reply_markup=markup)
            return True
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=markup)
    return True


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "")


def _chunks(text: str, max_len: int = 3800):
    while len(text) > max_len:
        cut = text.rfind("\n\n", 0, max_len)
        if cut < max_len // 2:
            cut = text.rfind("\n", 0, max_len)
        if cut < max_len // 2:
            cut = max_len
        yield text[:cut]
        text = text[cut:].lstrip("\n")
    if text:
        yield text


def open_chapter(bot, storage, chat_id, chapter_id) -> bool:
    try:
        chapter = storage.get_lesson_chapter(chapter_id)
    except LessonsUnavailableError:
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return False
    if chapter is None:
        bot.send_message(
            chat_id, "📚 Capitolo non trovato. Usa /lezioni.")
        return False
    rows = []
    if chapter.get("exercise_count"):
        rows.append([(
            "✏️ Esercizi",
            f"{CALLBACK_PREFIX}start:{chapter['chapter_id']}",
        )])
    rows.append([("← Capitoli", f"{CALLBACK_PREFIX}list")])
    markup = _markup(rows)
    content = chapter["content"]
    parts = list(_chunks(content))
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        try:
            bot.send_message(
                chat_id, part, parse_mode="HTML",
                reply_markup=markup if last else None,
            )
        except Exception:
            bot.send_message(
                chat_id, _strip_html(part),
                reply_markup=markup if last else None,
            )
    return True


def _load_exercises(storage, chapter_id):
    exercises = storage.list_lesson_exercises(chapter_id)
    for exercise in exercises:
        exercise["payload"] = parse_payload(exercise)
    return exercises


def start_run(bot, storage, chat_id, chapter_id,
              message_id=None) -> bool:
    try:
        exercises = _load_exercises(storage, chapter_id)
    except LessonsUnavailableError:
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return False
    except LessonPayloadError as e:
        logger.error(
            "Malformed lesson exercise chapter %s: %s", chapter_id, e)
        bot.send_message(
            chat_id,
            "⚠️ Un esercizio di questo capitolo non è valido. "
            "Segnalalo: lo correggiamo subito.",
        )
        return False
    if not exercises:
        bot.send_message(
            chat_id, "📚 Questo capitolo non ha ancora esercizi.")
        return False
    session_id = storage.start_lesson_session(
        chat_id, chapter_id,
        [e["exercise_id"] for e in exercises],
    )
    session = storage.get_lesson_session(chat_id, session_id)
    return _render_exercise(
        bot, storage, chat_id, session, exercises, message_id)


def _current(session, exercises):
    idx = session["current_idx"]
    ids = session["exercise_ids"]
    if idx >= len(ids):
        return None
    by_id = {e["exercise_id"]: e for e in exercises}
    return by_id.get(ids[idx])


def _render_exercise(bot, storage, chat_id, session, exercises,
                     message_id=None) -> bool:
    exercise = _current(session, exercises)
    if exercise is None:
        return _show_result(bot, storage, chat_id, session, message_id)
    total = len(session["exercise_ids"])
    idx = session["current_idx"]
    etype = exercise["exercise_type"]
    payload = exercise["payload"]
    head = f"✏️ Esercizio {idx + 1}/{total}\n\n{exercise['prompt']}"
    rows = []
    if etype in CHOICE_TYPES:
        order = shuffled_indices(
            session["session_id"], exercise["exercise_id"],
            len(payload["options"]))
        for display_idx, option_idx in enumerate(order):
            rows.append([(
                payload["options"][option_idx],
                f"{CALLBACK_PREFIX}ans:{session['session_id']}:"
                f"{exercise['exercise_id']}:{display_idx}",
            )])
    elif etype == "ordering":
        partial = _partial(session)
        tokens = payload["tokens"]
        order = shuffled_indices(
            session["session_id"], exercise["exercise_id"], len(tokens))
        built = " ".join(tokens[i] for i in partial)
        head += f"\n\nTocca le parole in ordine:\n{built or '…'}"
        row = []
        for token_idx in order:
            if token_idx in partial:
                continue
            row.append((
                tokens[token_idx],
                f"{CALLBACK_PREFIX}tok:{session['session_id']}:"
                f"{exercise['exercise_id']}:{token_idx}",
            ))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([
            ("Cancella", f"{CALLBACK_PREFIX}ord:"
             f"{session['session_id']}:{exercise['exercise_id']}:clear"),
            ("Conferma", f"{CALLBACK_PREFIX}ord:"
             f"{session['session_id']}:{exercise['exercise_id']}:submit"),
        ])
    elif etype in TEXT_TYPES:
        head += "\n\n✍️ Scrivi la risposta in chat."
    markup = _markup(rows) if rows else None
    if message_id:
        try:
            bot.edit_message_text(
                head, chat_id, message_id, reply_markup=markup)
            return True
        except Exception:
            pass
    bot.send_message(chat_id, head, reply_markup=markup)
    return True


def _partial(session) -> list[int]:
    raw = session.get("partial_answer")
    if not raw:
        return []
    try:
        value = json.loads(raw)
        return [int(i) for i in value] if isinstance(value, list) else []
    except (ValueError, TypeError):
        return []


def _feedback(bot, chat_id, session, exercise, correct,
              message_id, wrong_feedback=None):
    payload = exercise["payload"]
    if correct:
        text = "✅ Corretto!"
    else:
        text = "❌ Non proprio."
        if wrong_feedback:
            text += f"\n{wrong_feedback}"
        text += (
            f"\nRisposta corretta: "
            f"{correct_answer_text(exercise['exercise_type'], payload)}"
        )
    if exercise.get("explanation_it"):
        text += f"\n\n{exercise['explanation_it']}"
    total = len(session["exercise_ids"])
    done = session["current_idx"] >= total
    label = "Vedi il risultato 🏁" if done else "Avanti ➡️"
    markup = _markup([[(
        label, f"{CALLBACK_PREFIX}next:{session['session_id']}")]])
    # Always a new message: the answered exercise above stays
    # untouched so the whole run is reviewable scrolling up.
    bot.send_message(chat_id, text, reply_markup=markup)


def _show_result(bot, storage, chat_id, session, message_id=None):
    result = storage.finish_lesson_session(
        chat_id, session["session_id"])
    if result is None:
        bot.send_message(chat_id, STALE_TEXT)
        return False
    correct, total = result["correct"], result["total"]
    if correct == total:
        text = (
            f"✅ Capitolo completato! {correct}/{total} corretti.\n"
            "Il capitolo è marcato con la spunta verde."
        )
        rows = [[("← Capitoli", f"{CALLBACK_PREFIX}list")]]
    else:
        text = (
            f"🏁 {correct}/{total} corretti. "
            "Per completare il capitolo servono tutti corretti."
        )
        rows = [
            [("🔁 Rifai gli esercizi",
              f"{CALLBACK_PREFIX}redo:{session['chapter_id']}")],
            [("← Capitoli", f"{CALLBACK_PREFIX}list")],
        ]
    markup = _markup(rows)
    # New message: feedback history above stays reviewable.
    bot.send_message(chat_id, text, reply_markup=markup)
    return True


def _answer(bot, storage, chat_id, session, exercise, correct,
            message_id, wrong_feedback=None) -> bool:
    advanced = storage.advance_lesson_session(
        session["session_id"], session["current_idx"],
        1 if correct else 0)
    if not advanced:
        bot.send_message(chat_id, STALE_TEXT)
        return False
    session = dict(session)
    session["current_idx"] += 1
    session["correct_count"] += 1 if correct else 0
    session["partial_answer"] = None
    _feedback(bot, chat_id, session, exercise, correct,
              message_id, wrong_feedback)
    return True


def assess_lesson_warning(storage, gemini, chat_id, exercise,
                          text) -> None:
    """Scores a typed lesson answer 1-5; stores it when >= 4.

    Lessons are corrected deterministically, so unlike
    traduzione/conversation there is no Gemini reply to piggyback
    on: this is one small extra classification call, run in a
    daemon thread after the feedback so the lesson flow and its
    latency are unchanged. Any failure is logged only.
    """
    try:
        context = (
            f"Tipo esercizio: {exercise.get('exercise_type')}\n"
            f"{exercise.get('prompt_it') or ''}\n"
            f"Dati esercizio: {json.dumps(exercise.get('payload') or {}, ensure_ascii=False)[:2000]}")
        raw = gemini.generate_content(
            Prompts.lesson_warning(context, text))
        # Same tolerant JSON extraction as conversation replies.
        from handlers.conversation import parse_gemini_json
        data = parse_gemini_json(raw) or {}
        record_warning_if_needed(
            storage, chat_id, "lezioni", context, text,
            data.get("warning"))
    except Exception:
        logger.exception(
            "Lesson warning assessment failed for chat %s.",
            chat_id)


def handle_lesson_text_answer(bot, storage, chat_id, text,
                              gemini=None) -> bool:
    """Consumes a typed answer when a text exercise is current.

    Returns False when no lesson run is waiting for text, so the
    caller falls through to the normal handlers.
    """
    try:
        session = storage.get_active_lesson_session(chat_id)
    except LessonsUnavailableError:
        return False
    if session is None:
        return False
    try:
        exercises = _load_exercises(storage, session["chapter_id"])
    except (LessonsUnavailableError, LessonPayloadError):
        return False
    exercise = _current(session, exercises)
    if exercise is None or exercise["exercise_type"] not in TEXT_TYPES:
        return False
    correct = check_text(exercise["payload"], text)
    answered = _answer(
        bot, storage, chat_id, session, exercise, correct, None)
    if answered and gemini is not None:
        threading.Thread(
            target=assess_lesson_warning,
            args=(storage, gemini, chat_id, exercise, text),
            daemon=True,
        ).start()
    return answered


def handle_lesson_callback(bot, call, storage) -> bool:
    """Handles one ``lesson:`` tap. True when it was ours."""
    data = getattr(call, "data", "") or ""
    if not data.startswith(CALLBACK_PREFIX):
        return False
    chat_id = call.message.chat.id
    message_id = getattr(call.message, "message_id", None)
    parts = data[len(CALLBACK_PREFIX):].split(":")
    action = parts[0]

    def toast(text=None):
        try:
            bot.answer_callback_query(call.id, text=text)
        except Exception:
            pass

    try:
        if action == "list":
            toast()
            return send_lesson_list(bot, storage, chat_id, message_id)
        if action in ("ch", "start", "redo") and len(parts) == 2:
            toast()
            chapter_id = int(parts[1])
            if action == "ch":
                return open_chapter(bot, storage, chat_id, chapter_id)
            # Never edit the message carrying the button: the
            # lesson (start) and the result summary (redo) stay
            # visible, exercises run in new messages below.
            return start_run(bot, storage, chat_id, chapter_id)
        if action in ("ans", "tok", "ord", "next"):
            session_id = int(parts[1])
            session = storage.get_lesson_session(chat_id, session_id)
            if session is None or session["state"] != "active":
                toast(STALE_TEXT)
                return True
            exercises = _load_exercises(
                storage, session["chapter_id"])
            if action == "next":
                toast()
                # New message below; feedback stays permanent.
                return _render_exercise(
                    bot, storage, chat_id, session, exercises)
            exercise = _current(session, exercises)
            if exercise is None or exercise["exercise_id"] != int(parts[2]):
                toast(STALE_TEXT)
                return True
            payload = exercise["payload"]
            if action == "ans":
                display_idx = int(parts[3])
                order = shuffled_indices(
                    session_id, exercise["exercise_id"],
                    len(payload["options"]))
                correct = check_choice(payload, display_idx, order)
                wrong = None
                feedback = payload.get("feedback_wrong")
                if not correct and feedback and \
                        0 <= display_idx < len(order):
                    wrong = feedback[order[display_idx]]
                toast("✅ Corretto!" if correct else "❌")
                return _answer(
                    bot, storage, chat_id, session, exercise,
                    correct, message_id, wrong)
            if action == "tok":
                token_idx = int(parts[3])
                partial = _partial(session)
                if token_idx not in partial and \
                        0 <= token_idx < len(payload["tokens"]):
                    partial.append(token_idx)
                    storage.set_lesson_partial(
                        session_id, session["current_idx"],
                        json.dumps(partial))
                    session = dict(session)
                    session["partial_answer"] = json.dumps(partial)
                toast()
                return _render_exercise(
                    bot, storage, chat_id, session, exercises,
                    message_id)
            if action == "ord":
                if parts[3] == "clear":
                    storage.set_lesson_partial(
                        session_id, session["current_idx"], None)
                    session = dict(session)
                    session["partial_answer"] = None
                    toast()
                    return _render_exercise(
                        bot, storage, chat_id, session, exercises,
                        message_id)
                partial = _partial(session)
                if len(partial) < len(payload["tokens"]):
                    toast("Tocca tutte le parole prima di confermare.")
                    return True
                correct = check_ordering(payload, partial)
                toast("✅ Corretto!" if correct else "❌")
                return _answer(
                    bot, storage, chat_id, session, exercise,
                    correct, message_id)
    except LessonsUnavailableError:
        toast()
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return True
    except (ValueError, IndexError, LessonPayloadError) as e:
        logger.warning("Bad lesson callback %r: %s", data, e)
        toast(STALE_TEXT)
        return True
    logger.warning("Ignoring unknown lesson callback %r", data)
    toast()
    return True
