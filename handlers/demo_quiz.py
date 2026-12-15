"""
Static multiple-choice demo quiz (``demoquiz`` / ``/demoquiz``).

A fake, fixed 3-question A2 quiz to evaluate the Telegram UX of
a future deterministic learning path: inline-keyboard buttons,
immediate pre-written feedback per answer (including why each
specific wrong answer is wrong), progress, final score and
restart. No AI call, no DB read or write, no per-user state:
the question index and score travel in the buttons'
``callback_data`` (stateless; a tampered score only spoils the
demo for the tamperer).

Hidden on purpose: not listed in the ``?`` help. Inside
conversation mode ``demoquiz`` stays a conversation reply, like
every other command word.

Button taps arrive as ``callback_query`` updates, so the
webhook must be registered with ``callback_query`` in
``allowed_updates`` (services/telegram_webhook.py); after
deploying this, re-run the register CLI once.
"""
import logging
from dataclasses import dataclass

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import settings
from services.telegram_ux import react, send_milestone

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "dq:"


@dataclass(frozen=True)
class DemoQuestion:
    topic: str
    prompt: str
    options: tuple[str, ...]
    correct: int
    # One explanation per option, same order as ``options``: the
    # feedback for the tapped answer, right or wrong.
    feedback: tuple[str, ...]


QUESTIONS: tuple[DemoQuestion, ...] = (
    DemoQuestion(
        topic="Perfekt con sein",
        prompt="Completa la frase:\n\nGestern ___ ich ins Kino gegangen.",
        options=("bin", "habe", "war", "werde"),
        correct=0,
        feedback=(
            "Esatto: «gehen» è un verbo di movimento, quindi il "
            "Perfekt si forma con «sein»: ich bin gegangen.",
            "«haben» è l'ausiliare più comune, ma con i verbi di "
            "movimento come «gehen» si usa «sein»: ich bin gegangen.",
            "«war» è il Präteritum di «sein» (ich war = ero), ma qui "
            "c'è già il participio «gegangen»: serve il presente di "
            "«sein», cioè «bin».",
            "«werde» forma il futuro (ich werde gehen = andrò), ma "
            "«gestern» e il participio «gegangen» chiedono il "
            "Perfekt: ich bin gegangen.",
        ),
    ),
    DemoQuestion(
        topic="Dativo dopo «mit»",
        prompt="Completa la frase:\n\nIch fahre mit ___ Bus zur Arbeit.",
        options=("dem", "den", "der", "des"),
        correct=0,
        feedback=(
            "Esatto: «mit» regge sempre il dativo e «der Bus» è "
            "maschile: mit dem Bus.",
            "«den» è l'accusativo maschile, ma «mit» regge sempre "
            "il dativo: mit dem Bus.",
            "«der» al dativo è femminile, ma «Bus» è maschile "
            "(der Bus): mit dem Bus.",
            "«des» è il genitivo maschile/neutro; dopo «mit» serve "
            "il dativo: mit dem Bus.",
        ),
    ),
    DemoQuestion(
        topic="Ordine delle parole con «weil»",
        prompt="Completa la frase:\n\nIch bleibe zu Hause, weil ich krank ___.",
        options=("bin", "ist", "habe", "sein"),
        correct=0,
        feedback=(
            "Esatto: con «weil» il verbo va in fondo alla frase, e "
            "con «ich» la forma di «sein» è «bin».",
            "La posizione è giusta (verbo in fondo dopo «weil»), ma "
            "«ist» va con er/sie/es; con «ich» serve «bin».",
            "«krank» è un aggettivo e si usa con «sein», non con "
            "«haben»: ich bin krank.",
            "«sein» è l'infinito: va coniugato. Con «ich» diventa "
            "«bin», in fondo alla frase dopo «weil».",
        ),
    ),
)


def _answer_data(question: int, option: int, score: int) -> str:
    return f"{CALLBACK_PREFIX}a:{question}:{option}:{score}"


def _next_data(question: int, score: int) -> str:
    return f"{CALLBACK_PREFIX}n:{question}:{score}"


def _restart_data() -> str:
    return f"{CALLBACK_PREFIX}r"


def question_buttons(
    question: int, score: int
) -> list[list[tuple[str, str]]]:
    """Button rows (text, callback_data) for one question."""
    q = QUESTIONS[question]
    return [
        [(option, _answer_data(question, i, score))]
        for i, option in enumerate(q.options)
    ]


def feedback_buttons(
    question: int, score: int
) -> list[list[tuple[str, str]]]:
    """Button rows after answering: next question, or the result."""
    if question + 1 < len(QUESTIONS):
        return [[("Avanti ➡️", _next_data(question + 1, score))]]
    return [[("Vedi il risultato 🏁", _next_data(len(QUESTIONS), score))]]


def final_buttons() -> list[list[tuple[str, str]]]:
    return [[("Riprova 🔁", _restart_data())]]


def _markup(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    for row in rows:
        markup.add(
            *(
                InlineKeyboardButton(text, callback_data=data)
                for text, data in row
            )
        )
    return markup


def format_question(question: int) -> str:
    q = QUESTIONS[question]
    return (
        f"🎯 Quiz demo A2 — domanda {question + 1}/{len(QUESTIONS)}"
        f" · {q.topic}\n\n{q.prompt}"
    )


def format_feedback(question: int, option: int, score: int) -> str:
    q = QUESTIONS[question]
    right = option == q.correct
    head = "✅ Giusto!" if right else "❌ Non proprio."
    return (
        f"{head}\n\n{q.feedback[option]}\n\n"
        f"Punteggio: {score}/{question + 1}"
    )


def format_final(score: int) -> str:
    total = len(QUESTIONS)
    if score == total:
        verdict = "Perfetto! Questo è il livello che vogliamo. 🎉"
    elif score == total - 1:
        verdict = "Molto bene, ci sei quasi!"
    else:
        verdict = "Ottimo inizio: è esattamente così che si impara."
    return (
        f"🏁 Quiz demo finito: {score}/{total}\n\n{verdict}\n\n"
        "Questo è solo un assaggio statico: nel percorso completo "
        "ogni lezione avrà i suoi esercizi, con spiegazioni per "
        "ogni risposta."
    )


def start_demo_quiz(bot, chat_id) -> None:
    """Sends the first demo question with its inline keyboard."""
    bot.send_message(
        chat_id,
        format_question(0),
        reply_markup=_markup(question_buttons(0, 0)),
    )


def _parse_ints(parts: list[str]) -> list[int] | None:
    try:
        return [int(part) for part in parts]
    except ValueError:
        return None


def handle_demo_callback(bot, call) -> bool:
    """Handles one ``dq:`` button tap. True when it was ours.

    Stateless: question/score come from ``callback_data`` and are
    range-checked; anything malformed is answered and ignored so
    the button never spins forever.
    """
    data = getattr(call, "data", "") or ""
    if not data.startswith(CALLBACK_PREFIX):
        return False
    chat_id = call.message.chat.id
    message_id = call.message.message_id
    parts = data[len(CALLBACK_PREFIX):].split(":")
    action = parts[0]

    def edit(text, rows):
        bot.edit_message_text(
            text,
            chat_id,
            message_id,
            reply_markup=_markup(rows),
        )

    if action == "r" and len(parts) == 1:
        bot.answer_callback_query(call.id)
        edit(format_question(0), question_buttons(0, 0))
        return True

    numbers = _parse_ints(parts[1:])
    if numbers is None:
        bot.answer_callback_query(call.id)
        return True

    if action == "a" and len(numbers) == 3:
        question, option, score = numbers
        if not (0 <= question < len(QUESTIONS)):
            bot.answer_callback_query(call.id)
            return True
        q = QUESTIONS[question]
        if not (0 <= option < len(q.options)):
            bot.answer_callback_query(call.id)
            return True
        score = max(0, min(score, question))
        if option == q.correct:
            score += 1
        bot.answer_callback_query(
            call.id, text="✅ Giusto!" if option == q.correct else "❌"
        )
        if option == q.correct:
            react(bot, chat_id, message_id, "✅")
        edit(
            format_feedback(question, option, score),
            feedback_buttons(question, score),
        )
        return True

    if action == "n" and len(numbers) == 2:
        question, score = numbers
        score = max(0, min(score, len(QUESTIONS)))
        bot.answer_callback_query(call.id)
        if 0 <= question < len(QUESTIONS):
            edit(format_question(question), question_buttons(question, score))
        elif question == len(QUESTIONS):
            edit(format_final(score), final_buttons())
            effect_id = getattr(settings, "telegram_message_effect_id", "")
            if score == len(QUESTIONS) and effect_id:
                send_milestone(
                    bot, chat_id,
                    "🎉 Quiz perfetto! Weiter so!",
                    effect_id=effect_id,
                )
        return True

    logger.warning("Ignoring malformed demo-quiz callback %r", data)
    bot.answer_callback_query(call.id)
    return True
