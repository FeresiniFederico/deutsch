"""
Storage interface for the German learning bot.

The sole implementation is
``services.oracle_storage.OracleStorage`` (Oracle Autonomous
Database, multi-user, one row per chat_id), created by
``services.create_storage()``. Callers only ever talk to this
interface, never to the concrete backend. The non-abstract
defaults below exist for test doubles and deploy-ahead-of-
migration degradation, not for a second backend.

What is stored (all per chat_id):

- **User**: registration/tier/status. A new chat is registered
  as ``free`` on ``/start`` (``ensure_user``).
- **Context**: learning context, only word lists as single
  strings: one common word list per CEFR level
  (``context_levels.context_text``) plus the user's personal
  word-list blob (``users.personal_context``, full, no cap),
  merged at read time; no row per word.
- **Exercise**: latest per-user current exercise.
- **Streak / last run date**: users row.
- **Conversation status / history**: users.status + session
  messages (last 7).
- **Level**: CEFR level code (``users.level_code``, fallback
  A1) framing AI prompts as certificate-exam preparation.
- **Role**: numeric authorization value from the DB ``roles``
  table (``user`` = 100, ``admin`` = 9999; migration 0008).
- **Word of the day**: last word sent + date; plus the shared
  20-word midnight pool (migration 0011, claim row 0016) each
  user walks with ``users.word_of_day_index``.
- **Always-ready next exercise/text** (migrations 0010/0011):
  one stored row per user, replenished async after
  reply/consumption; legacy ``daily_pregenerated`` rows are
  still honoured once as a transition fallback.
- **Pinned progress card** (migration 0009), **audio file_id
  cache** (0012), **flashcard sessions** (0013).
- **Daily send claims** (migration 0014): ``sent_daily`` one
  row per user; a 30-minute sweeper on every instance
  atomically claims eligible rows so two instances never send
  the same user twice. ``last_sent_at`` is anchored to the
  scheduled morning time of the send day.
- **Webhook dedupe** (migration 0015): ``processed_updates``
  one row per Telegram update_id.
- **Lessons** (migration 0017): chapters per CEFR level with
  deterministic exercises, per-user chapter progress (green
  check on a 100% run) and attempt sessions. All chapters
  open, no unlocking; content editable in DB without deploy.
- **Personal-words wizard** (migration 0018): one DB-backed
  wizard state per chat for the ``/parola`` add/edit/delete
  flow over ``users.personal_context`` (still one string).
"""

from abc import ABC, abstractmethod

class LessonsUnavailableError(RuntimeError):
    """Lesson tables missing (deploy ahead of migration 0017)."""


class PersonalWordsUnavailableError(RuntimeError):
    """Wizard table missing (deploy ahead of migration 0018)."""


# Mode status values (users.status, lowercase in DB). Empty
# string / "idle" means no mode: the 8 pinned home buttons
# show below the input. Exactly one mode at a time, stored in
# DB so either instance routes the next message the same way.
CONVERSATION_STATUS = "CONVERSATION"
TRADUZIONE_STATUS = "TRADUZIONE"
LEZIONI_STATUS = "LEZIONI"
MODE_STATUSES = (CONVERSATION_STATUS, TRADUZIONE_STATUS, LEZIONI_STATUS)

# Only the last messages of a conversation are kept, so the
# history stays small and the Gemini prompt stays focused.
MAX_CONVERSATION_HISTORY = 7

# DB role values (roles table, migration 0008). Authorization
# compares numeric values so future roles can slot between
# user and admin without changing call sites.
USER_ROLE_VALUE = 100
ADMIN_ROLE_VALUE = 9999


def trim_conversation_history(messages: list[dict]) -> list[dict]:
    """At most MAX_CONVERSATION_HISTORY messages, scenario pinned.

    The scenario entry carries the conversation goal; a plain
    last-7 slice dropped it after about three turns, which is
    exactly when the conversation lost its direction
    (Federico, 2026-12-22). Keep the scenario plus the most
    recent other messages, still 7 entries in total.
    """
    messages = list(messages)
    scenario = next(
        (m for m in messages
         if isinstance(m, dict) and m.get("role") == "scenario"),
        None,
    )
    if scenario is None:
        return messages[-MAX_CONVERSATION_HISTORY:]
    rest = [m for m in messages if m is not scenario]
    return [scenario] + rest[-(MAX_CONVERSATION_HISTORY - 1):]


class StorageService(ABC):
    """Interface for reading and writing the bot's stored data."""

    # -- User registration / tier -------------------------------------
    # Non-abstract defaults for test doubles: no registration,
    # everyone free. OracleStorage overrides all of these.

    def ensure_user(self, chat_id, username=None, first_name=None) -> bool:
        """Registers ``chat_id`` as a free user if new.

        Idempotent: existing users keep tier/status. Returns True
        when a new user was created. Default: no-op.
        """
        return False

    def is_user_registered(self, chat_id) -> bool:
        """True when chat_id already has a users row."""
        return False

    def is_registration_open(self) -> bool:
        """Global new-registration guard (default: open)."""
        return getattr(self, "_registration_open", True)

    def set_registration_open(self, open_: bool) -> bool:
        """Sets guard; returns previous state. Oracle persists it."""
        previous = self.is_registration_open()
        self._registration_open = bool(open_)
        return previous

    def get_user_tier(self, chat_id) -> str:
        """Returns "free" / "paying" / "blocked" for ``chat_id``."""
        return "free"

    def apply_subscription_event(self, **event) -> str:
        """Applies one provider payment event atomically.

        Dedupes on (provider, event_id), upserts the subscription
        row and mirrors tier/plan/period-end onto ``users``.
        Returns "applied" or "duplicate". Default: unsupported
        (website payments need the Oracle backend; the webhook
        then fails visibly and Stripe retries).
        """
        raise NotImplementedError(
            "apply_subscription_event needs the Oracle backend")

    def get_user_role_value(self, chat_id) -> int:
        """Numeric DB role value for ``chat_id``.

        Oracle joins ``users.role_code`` to ``roles.role_value``
        (user=100, admin=9999). Default 0: backends without
        roles authorize nobody as admin.
        """
        return 0

    def is_admin(self, chat_id) -> bool:
        """True when the chat's role value reaches admin."""
        return self.get_user_role_value(chat_id) >= ADMIN_ROLE_VALUE

    # -- Prompt warnings -------------------------------------------
    # Scores >= 4 from traduzione/conversation/lezioni inputs
    # (services/warnings.py). Default in-memory list for test
    # doubles; Oracle persists to prompt_warnings (migration
    # 0022).

    def record_prompt_warning(self, chat_id, source: str,
                              warning_level: int, context: str,
                              reply: str) -> None:
        rows = getattr(self, "_prompt_warnings", None)
        if rows is None:
            rows = self._prompt_warnings = []
        rows.append({
            "warning_id": len(rows) + 1, "chat_id": chat_id,
            "source": source, "warning_level": warning_level,
            "context_text": context, "reply_text": reply,
            "created_at": None,
        })

    def list_prompt_warnings(self, limit: int = 500) -> list[dict]:
        rows = getattr(self, "_prompt_warnings", [])
        return list(reversed(rows))[:limit]

    def list_admin_chat_ids(self) -> list[int]:
        """Chat ids whose role value reaches admin (menu scope).

        Default: none. Display only --
        authorization always re-checks the role in handlers.
        """
        return []

    # -- Pinned progress card ----------------------------------------
    # Non-abstract defaults: backends without per-user storage
    # for the card id send the card unpinned.

    supports_pinned_progress: bool = False

    def get_pinned_progress_message_id(self, chat_id) -> int | None:
        """Telegram message id of the pinned progress card, or None."""
        return None

    def set_pinned_progress_message_id(self, chat_id, message_id) -> None:
        """Stores the progress-card message id. Default: no-op."""
        return None

    def get_user_level(self, chat_id=None) -> str:
        """CEFR level code for ``chat_id`` (prompt framing).

        Reads ``users.level_code`` (fallback A1).
        """
        return "A1"

    def set_user_level(self, chat_id, level: str) -> None:
        """Stores the CEFR level chosen by the user.

        ``level`` must already be validated against the CEFR
        whitelist by the caller. Default: no-op.
        """
        return None

    # -- Word of the day ---------------------------------------------
    # Non-abstract defaults: backends without storage for it
    # simply never remember yesterday's word.

    def get_last_word_of_day(self, chat_id=None) -> tuple[str, str] | None:
        """(word, YYYY-MM-DD) of the last word of the day, or None."""
        return None

    def set_last_word_of_day(self, word: str, date_str: str,
                             chat_id=None) -> None:
        """Records the morning word of the day sent on ``date_str``."""
        return None

    def set_last_word(self, word: str, chat_id=None) -> None:
        """Records a manually requested word (``word`` command).

        Updates the stored word value only, never the morning
        date, so a manual word cannot mark the morning word of
        the day as already sent. The next pick (manual or
        morning) excludes it.
        """
        return None

    # -- Daily pre-generation -----------------------------------------
    # Legacy daily_pregenerated rows (old 04:00 job) are still
    # read once as a transition fallback.

    supports_pregeneration: bool = False

    def list_eligible_chat_ids(
        self, after_chat_id=None, limit: int = 50,
    ) -> list[int]:
        """Chat ids eligible for the daily send, keyset-paginated.

        Returns up to ``limit`` ids greater than
        ``after_chat_id`` (from the start when None), ascending.
        Blocked users are excluded. Default: nobody.
        """
        return []

    def get_pregenerated(self, chat_id, date_str: str) -> dict | None:
        """Stored pre-generated content for one user/day, or None.

        Dict keys: chat_id, date, exercise_text, pending_context
        (legacy column, ignored), word,
        word_message, status ("ready" / "sent" / "failed"),
        error_message. Default: None.
        """
        return None

    def save_pregenerated(
        self, chat_id, date_str: str, exercise_text: str,
        pending_context: str | None = None,
        word: str | None = None,
        word_message: str | None = None,
    ) -> None:
        """Stores ready-to-send content for one user/day.

        Upsert: overwrites a missing/failed/ready row but must
        never overwrite a row already marked sent. Default:
        no-op.
        """
        return None

    def mark_pregenerated_sent(self, chat_id, date_str: str) -> None:
        """Marks the stored content as sent. Default: no-op."""
        return None

    def mark_pregenerated_failed(
        self, chat_id, date_str: str, error: str | None = None,
    ) -> None:
        """Records a generation failure for one user/day.

        Creates the row when generation failed before anything
        could be saved, so the morning send can see the failure
        and retry on the fly. Never overwrites a sent row.
        Default: no-op.
        """
        return None

    # -- Always-ready next exercise (migration 0010) -------------
    # One stored next exercise per user, generated async after
    # a reply/consumption.

    def get_next_exercise(self, chat_id) -> dict | None:
        """Stored next exercise {exercise_text, pending_context,
        status, error_message} or None. Default: None."""
        return None

    def save_next_exercise(self, chat_id, exercise_text: str,
                           pending_context: str | None = None) -> None:
        """Upserts the ready next exercise. Default: no-op."""
        return None

    def clear_next_exercise(self, chat_id) -> None:
        """Removes the stored next exercise after consumption."""
        return None

    def mark_next_exercise_failed(self, chat_id,
                                  error: str | None = None) -> None:
        """Records a failed next-exercise generation (retry on
        next trigger). Default: no-op."""
        return None


    # -- Daily send claims / sweeper (migration 0014) -------------
    # sent_daily: one claim row per user. The sweeper (every
    # 30 min, every instance) claims eligible rows atomically;
    # success is judged on the exercise only (word is
    # best-effort).

    supports_sent_daily: bool = False

    def ensure_sent_daily_rows(self) -> None:
        """Backfills a claim row for every user missing one."""
        return None

    def claim_sent_daily(self, *, exclude_chat_ids=(), now,
                         claimed_by: str = "") -> dict | None:
        """Atomically claims one eligible row, or None.

        Eligible: tier not blocked, status null or stale
        ``processing`` (claimed >15 min ago), last_sent_at
        null or >23h before ``now``, failed_count < 30, and
        chat not in ``exclude_chat_ids`` (attempted this run).
        Returns {chat_id, failed_count}. The claim commits
        before any sending: no locks held across Telegram.
        """
        return None

    def mark_sent_daily_success(self, chat_id, anchor) -> None:
        """status=null, failed_count=0, last_sent_at=anchor
        (scheduled morning time of the send day)."""
        return None

    def mark_sent_daily_failed(self, chat_id, *, park: bool = False) -> None:
        """status=null, failed_count += 1 (or =30 when park,
        e.g. Telegram 403: user blocked the bot)."""
        return None

    # -- Webhook dedupe (migration 0015) --------------------------
    # processed_updates: one row per Telegram update_id, inserted
    # atomically before processing so a retry landing on another
    # instance is dropped.

    supports_processed_updates: bool = False

    def record_update_if_new(self, update_id: int) -> bool:
        """Atomically records ``update_id``.

        True when this delivery is the first (process it), False
        when it was already recorded (duplicate: answer 200 and
        skip). Raises on backend errors; the caller falls back
        to the in-memory guard and logs critically.
        """
        return True

    def cleanup_processed_updates(self, days: int = 7) -> int:
        """Deletes dedupe rows older than ``days``; returns count."""
        return 0

    # -- Shared word queue (migration 0025) -----------------------
    # About 100 pre-generated words consumed by all customers via
    # one monotonic served counter (never reset). Refill appends
    # the next batch at 20 remaining; consumed rows are pruned
    # keeping the last 100 as an emergency reservoir.
    # Defaults: unsupported (single-word generation fallback).

    supports_word_queue: bool = False

    def get_level_contexts(self) -> dict[str, str]:
        """Raw common word lists by CEFR level.

        Placeholder/empty levels may be present; the queue
        builder skips levels with no parseable entries. Default:
        no level contexts known.
        """
        return {}

    def get_word_queue_status(self) -> dict:
        """{counter, max_id, remaining, total} for the queue."""
        return {"counter": 0, "max_id": 0, "remaining": 0,
                "total": 0}

    def get_word_queue_words(self) -> list[str]:
        """Words currently retained in the queue (dedupe input)."""
        return []

    def claim_word_queue_refill(self, claimed_by: str = "") -> bool:
        """Atomically claims queue refill generation.

        True when this instance may generate (no claim or claim
        older than the lease), False when another instance holds
        a fresh claim. Default True.
        """
        return True

    def append_word_queue(self, entries: list[dict]) -> None:
        """Appends entries [{level, word, message}] to the queue."""
        return None

    def prune_word_queue(self, keep_behind: int = 100) -> int:
        """Deletes consumed rows older than the reservoir window."""
        return 0

    def take_next_queue_word(self) -> dict | None:
        """Advances the global counter by one if a fresh row
        exists and returns {id, word, message, remaining};
        None when the queue is exhausted or empty. The counter
        never advances past the last generated row."""
        return None

    def take_reservoir_queue_word(self) -> dict | None:
        """Random retained row {id, word, message} without
        advancing the counter; None when the queue is empty."""
        return None

    # -- Always-ready next text (migration 0011) ------------------
    # One stored reading text per user, generated async after
    # consumption.

    supports_next_text: bool = False

    def get_next_text(self, chat_id) -> dict | None:
        """Stored next text {text, status, error_message} or None."""
        return None

    def save_next_text(self, chat_id, text: str) -> None:
        """Upserts the ready next text. Default: no-op."""
        return None

    def clear_next_text(self, chat_id) -> None:
        """Removes the stored next text after consumption."""
        return None

    def mark_next_text_failed(self, chat_id,
                              error: str | None = None) -> None:
        """Records a failed next-text generation. Default: no-op."""
        return None

    # -- Audio file_id cache (migration 0012) -----------------------
    # Telegram stores the uploaded audio; we keep only its
    # file_id + the hash of the exercise it belongs to (+ caption
    # so a resend looks identical). Default: in-process cache
    # (deploy ahead of migration 0012); OracleStorage overrides
    # with users-row columns.

    def _audio_cache_store(self) -> dict:
        store = self.__dict__.get("_audio_cache")
        if store is None:
            store = {}
            self.__dict__["_audio_cache"] = store
        return store

    def get_audio_cache(self, chat_id) -> dict | None:
        """{file_id, exercise_hash, caption} or None."""
        entry = self._audio_cache_store().get(str(chat_id))
        return dict(entry) if entry else None

    def set_audio_cache(self, chat_id, file_id: str,
                        exercise_hash: str,
                        caption: str | None = None) -> None:
        self._audio_cache_store()[str(chat_id)] = {
            "file_id": file_id,
            "exercise_hash": exercise_hash,
            "caption": caption,
        }

    def clear_audio_cache(self, chat_id) -> None:
        self._audio_cache_store().pop(str(chat_id), None)
    # -- Flashcard sessions (migration 0013) -----------------------
    # One card set per session; buttons carry only the session
    # id, so sets survive restarts.

    supports_flashcard_sessions: bool = False

    def save_flashcard_session(self, chat_id, session_id: str,
                               cards: list[dict]) -> str | None:
        """Stores a card set; returns the session id or None."""
        return None

    def get_flashcard_session(self, chat_id,
                              session_id: str) -> list[dict] | None:
        """Cards of ``session_id`` owned by ``chat_id``, or None."""
        return None

    # -- Lessons (migration 0017) -----------------------------------
    # Chapters per level, deterministic exercises, progress and
    # attempt sessions. Defaults raise LessonsUnavailableError so
    # the handler can show a visible Italian message.

    supports_lessons: bool = False

    def list_lesson_chapters(self, chat_id, level: str) -> list[dict]:
        """Published chapters of ``level`` ordered by position.

        Each: {chapter_id, slug, position, title_it, completed,
        exercise_count}. Position uses 10-step gaps (10, 20, ...)
        so chapters can be inserted between existing ones.
        """
        raise LessonsUnavailableError("lessons not available")

    def get_lesson_chapter(self, chapter_id) -> dict | None:
        """One published chapter with content, or None."""
        raise LessonsUnavailableError("lessons not available")

    def list_lesson_exercises(self, chapter_id) -> list[dict]:
        """Published exercises of a chapter, ordered by position."""
        raise LessonsUnavailableError("lessons not available")

    def start_lesson_session(self, chat_id, chapter_id,
                             exercise_ids: list[int]) -> int:
        """Abandons any active session, starts a new run.

        Returns the new session_id; exercise_ids is the snapshot
        of the run in order.
        """
        raise LessonsUnavailableError("lessons not available")

    def get_lesson_session(self, chat_id, session_id) -> dict | None:
        """Session owned by chat_id, or None."""
        raise LessonsUnavailableError("lessons not available")

    def get_active_lesson_session(self, chat_id) -> dict | None:
        """The chat's active (unexpired) session, or None."""
        raise LessonsUnavailableError("lessons not available")

    def set_lesson_partial(self, session_id, expected_idx: int,
                           partial: str | None) -> bool:
        """Stores ordering partial taps; False when stale."""
        raise LessonsUnavailableError("lessons not available")

    def advance_lesson_session(self, session_id, expected_idx: int,
                               correct_delta: int) -> bool:
        """Conditional advance; False when already advanced."""
        raise LessonsUnavailableError("lessons not available")

    def finish_lesson_session(self, chat_id, session_id) -> dict | None:
        """Finishes a completed run + upserts progress atomically.

        Returns {correct, total, completed, attempts} or None
        when the session was already finished/abandoned.
        """
        raise LessonsUnavailableError("lessons not available")

    def abandon_lesson_sessions(self, chat_id) -> None:
        """Abandons the chat's active session (level change)."""
        return None

    # -- Lesson media file_id cache (migration 0026) --------------
    # Long lesson audio + skit clip live in OCI Object Storage;
    # Telegram's file_id is cached per (level, slug, kind) after
    # the first send and replaced if Telegram invalidates it
    # (services/lesson_media.py). Defaults: no cache, media
    # buttons degrade to "non ancora disponibile".

    def get_lesson_media(self, level_code, slug, kind):
        """{object_key, telegram_file_id} or None."""
        return None

    def set_lesson_media_file_id(self, level_code, slug, kind,
                                 object_key, file_id) -> None:
        """Upserts the cached file_id. Default: no-op."""
        return None

    # -- Personal-words wizard (migration 0018) --------------------
    # One DB-backed wizard state per chat (multi-instance safe:
    # a step started on one instance continues on the other).
    # Defaults raise PersonalWordsUnavailableError so the
    # handler can show a visible Italian message and never
    # intercept typed input.

    supports_personal_words: bool = False

    def get_personal_context(self, chat_id) -> str:
        """The user's personal word-list blob only (no common
        level list merged in)."""
        raise PersonalWordsUnavailableError(
            "personal words not available")

    def get_common_context(self, chat_id) -> str:
        """The common level word list for the user's level only
        (no personal blob merged in), for the /parola duplicate
        check. Default: no common list known."""
        return ""

    def set_personal_context(self, chat_id, text: str) -> None:
        """Replaces the personal word-list blob with ``text``."""
        raise PersonalWordsUnavailableError(
            "personal words not available")

    def get_personal_word_wizard(self, chat_id) -> dict | None:
        """Wizard {step, data, expired} for the chat, or None
        when there is none. Expired rows are flagged, not
        hidden, so the handler can tell the user once."""
        raise PersonalWordsUnavailableError(
            "personal words not available")

    def set_personal_word_wizard(self, chat_id, step: str,
                                 data: dict) -> None:
        """Upserts the chat's one wizard state (expiry refreshed)."""
        raise PersonalWordsUnavailableError(
            "personal words not available")

    def clear_personal_word_wizard(self, chat_id) -> bool:
        """Deletes the wizard state; True when one existed.

        The delete is the atomic claim that stops a double tap
        on two instances from saving twice.
        """
        raise PersonalWordsUnavailableError(
            "personal words not available")


    # -- Context -----------------------------------------------------

    @abstractmethod
    def get_context(self, chat_id=None) -> str:
        """Returns the learning context for ``chat_id``.

        Common level word list + personal word-list blob
        (never empty: built-in fallback word list).
        """

    @abstractmethod
    def read_full_context(self, chat_id=None) -> str:
        """Returns the full learning context as a single string."""

    @abstractmethod
    def update_context(self, text: str, chat_id=None) -> None:
        """Adds ``text`` as a new context entry.

        Appends to the user's personal word-list blob.
        """

    @abstractmethod
    def replace_context(self, text: str, chat_id=None) -> None:
        """Replaces the whole learning context with ``text``."""

    # -- Exercise ----------------------------------------------------

    @abstractmethod
    def get_exercise(self, chat_id=None) -> str:
        """Returns the current daily exercise for ``chat_id``."""

    @abstractmethod
    def update_exercise(self, text: str, chat_id=None) -> None:
        """Stores ``text`` as the current exercise for ``chat_id``."""

    def clear_current_exercise(self, chat_id=None) -> None:
        """Mark the current exercise solved/discarded.

        After this, get_exercise returns "" so /traduzione
        serves the next exercise instead of resending the
        solved one. Default stores an empty current exercise;
        backends must make the empty latest row win over
        older exercises. Oracle overrides this: '' is NULL
        there, so it marks answered_at instead.
        """
        self.update_exercise("", chat_id)

    # -- Streak ------------------------------------------------------

    @abstractmethod
    def get_streak(self, chat_id=None) -> tuple[int, int]:
        """Returns (current_streak, max_streak), or (0, 0) when unset."""

    @abstractmethod
    def update_streak(self, streak: int, max_streak: int, chat_id=None) -> None:
        """Stores the current and maximum streak for ``chat_id``."""

    # -- Daily routine -----------------------------------------------

    @abstractmethod
    def get_last_run_date(self, chat_id=None) -> str | None:
        """Returns the last daily-run date (YYYY-MM-DD) or None."""

    @abstractmethod
    def update_last_run_date(self, date_str: str, chat_id=None) -> None:
        """Stores ``date_str`` as the last daily-run date."""

    # -- Mode status -------------------------------------------------
    # get/set_user_status are the general mode API; the
    # conversation pair stays as a narrow wrapper for existing
    # callers/test doubles. Defaults route through the
    # conversation pair so simple fakes storing one status
    # string keep working for every mode.

    def get_user_status(self, chat_id: int | str) -> str:
        """Current mode status (``MODE_STATUSES``) or "" (idle)."""
        return self.get_conversation_status(chat_id)

    def set_user_status(self, chat_id: int | str, status: str) -> None:
        """Stores mode status (empty string = idle, no mode)."""
        self.set_conversation_status(chat_id, status)

    @abstractmethod
    def get_conversation_status(self, chat_id: int | str) -> str:
        """``CONVERSATION_STATUS`` while in conversation mode, else ""."""

    @abstractmethod
    def set_conversation_status(self, chat_id: int | str, status: str) -> None:
        """Stores conversation status (empty string leaves the mode)."""

    @abstractmethod
    def get_conversation_history(self, chat_id: int | str) -> list[dict]:
        """Last <=7 history message dicts (role/text), oldest first."""

    @abstractmethod
    def set_conversation_history(self, chat_id: int | str, messages: list[dict]) -> None:
        """Stores history, keeping only the last 7 messages."""
