"""
Storage interface for the German learning bot.

This module defines the contract that every storage backend must
implement, independently of where the data actually lives.

Implementations:

- ``services.oracle_storage.OracleStorage`` — Oracle Autonomous
  Database, multi-user (one row per chat_id). This is the default
  (``STORAGE_BACKEND=oracle``).
- ``services.sheets.SheetsService`` (alias
  ``GoogleSheetsStorage``) — Google Sheets, single-learner. Kept
  as the rollback: ``STORAGE_BACKEND=sheets``.

Select the backend in ``services.create_storage()``; callers only
ever talk to this interface, never to a concrete backend.

What is stored
---------------
All state is per chat where the backend supports it (``chat_id``
parameter; the Sheets cells are single-learner globals and ignore
it):

- **User**: registration/tier/status per chat_id. A new chat is
  registered as ``free`` on ``/start`` (``ensure_user``).
- **Context**: learning context, only word lists as single
  strings. Oracle: one common word list per CEFR level
  (``context_levels.context_text``) plus the user's personal
  word-list blob (``users.personal_context``, full, no cap),
  merged at read time; no row per word. Sheets: block from
  cell A10 downwards.
- **Exercise**: current daily exercise. Oracle: latest
  per-user exercise. Sheets: cell Z10.
- **Streak**: current/maximum consecutive-day streak. Oracle:
  users row. Sheets: JSON in cell E10.
- **Last run date**: YYYY-MM-DD of the last daily exercise run.
  Oracle: users row. Sheets: cell F10.
- **Conversation status / history**: Oracle: users.status +
  session messages (last 7). Sheets: cells K10 / J10.
- **Level**: CEFR level code (``users.level_code``) used to
  frame AI prompts as certificate-exam preparation for that
  level. Sheets has no per-user level: DEFAULT_LEVEL.
- **Role**: numeric authorization value from the DB ``roles``
  table (``user`` = 100, ``admin`` = 9999; migration 0008).
  Sheets has no roles and returns 0, so admin-only features
  such as ``/logs`` stay disabled in the rollback.
- **Word of the day**: last word sent + date, so the morning
  word does not repeat on consecutive days.
- **Daily pre-generation** (Oracle only): word + exercise
  generated ahead of the morning send (04:00) and stored per
  user/day in ``daily_pregenerated``; see
  ``services/daily_pregen.py``. Backends without it (Sheets)
  keep the interface defaults below and the bot keeps the
  single-chat morning task.
- **Pinned progress card** (Oracle only): Telegram message id
  of the progress card edited in place
  (``users.pinned_progress_message_id``, migration 0009).
  Sheets keeps the defaults: card sent unpinned.
- **Admin chat ids**: chats whose DB role reaches admin, for
  the per-chat Telegram command-menu scope. Sheets: none.
- **Word-of-the-day pool** (Oracle only, migration 0011): 20
  shared, level-independent words generated once at midnight
  (``word_of_day_pool``); each user walks it with
  ``users.word_of_day_index`` (1..20, wrapping). Sheets keeps
  on-demand generation.
- **Flashcard sessions** (Oracle only, migration 0013):
  structured card sets (``flashcard_sessions.cards_json``)
  rendered one card at a time with show/hide buttons.
- **Daily send claims** (Oracle only, migration 0014):
  ``sent_daily`` one row per user; a 30-minute sweeper on
  every instance atomically claims eligible rows (status
  null or stale ``processing`` lease, last_sent null or
  >23h old, failed_count < 30) so two instances never send
  the same user twice. ``last_sent_at`` is anchored to the
  scheduled morning time of the send day, not the actual
  (possibly late) success time. Sheets keeps the single-chat
  07:00 task.
- **Always-ready next text** (Oracle only, migration 0011):
  one stored ``text`` reading per user (``next_text``),
  replenished async after consumption, like next_exercise.
"""

from abc import ABC, abstractmethod

# Status value stored while a chat is in conversation mode.
CONVERSATION_STATUS = "CONVERSATION"

# Only the last messages of a conversation are kept, so the
# history stays small and the Gemini prompt stays focused.
MAX_CONVERSATION_HISTORY = 7

# DB role values (roles table, migration 0008). Authorization
# compares numeric values so future roles can slot between
# user and admin without changing call sites.
USER_ROLE_VALUE = 100
ADMIN_ROLE_VALUE = 9999


def trim_conversation_history(messages: list[dict]) -> list[dict]:
    """Returns at most the last MAX_CONVERSATION_HISTORY messages."""
    return list(messages)[-MAX_CONVERSATION_HISTORY:]


class StorageService(ABC):
    """Interface for reading and writing the bot's stored data."""

    # -- User registration / tier -------------------------------------
    # Non-abstract defaults keep single-learner backends (Sheets)
    # working unchanged: no registration, everyone free.

    def ensure_user(self, chat_id, username=None, first_name=None) -> bool:
        """Registers ``chat_id`` as a free user if new.

        Idempotent: existing users keep tier/status. Returns True
        when a new user was created. Default: no-op (Sheets).
        """
        return False

    def get_user_tier(self, chat_id) -> str:
        """Returns "free" / "paying" / "blocked" for ``chat_id``."""
        return "free"

    def get_user_role_value(self, chat_id) -> int:
        """Numeric DB role value for ``chat_id``.

        Oracle joins ``users.role_code`` to ``roles.role_value``
        (user=100, admin=9999). Default 0: backends without
        roles (Sheets rollback) authorize nobody as admin.
        """
        return 0

    def is_admin(self, chat_id) -> bool:
        """True when the chat's role value reaches admin."""
        return self.get_user_role_value(chat_id) >= ADMIN_ROLE_VALUE

    def list_admin_chat_ids(self) -> list[int]:
        """Chat ids whose role value reaches admin (menu scope).

        Default: none (Sheets has no roles). Display only --
        authorization always re-checks the role in handlers.
        """
        return []

    # -- Pinned progress card ----------------------------------------
    # Non-abstract defaults: backends without per-user storage
    # for the card id (Sheets rollback) send the card unpinned.

    supports_pinned_progress: bool = False

    def get_pinned_progress_message_id(self, chat_id) -> int | None:
        """Telegram message id of the pinned progress card, or None."""
        return None

    def set_pinned_progress_message_id(self, chat_id, message_id) -> None:
        """Stores the progress-card message id. Default: no-op."""
        return None

    def get_user_level(self, chat_id=None) -> str:
        """CEFR level code for ``chat_id`` (prompt framing).

        Oracle reads ``users.level_code`` (fallback A1). Default
        A1 for backends without a level; Sheets overrides with
        the configurable DEFAULT_LEVEL (default A1).
        """
        return "A1"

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
    # Non-abstract defaults: backends without pre-generation
    # (Sheets rollback) report supports_pregeneration=False and
    # every method is a no-op, so the bot keeps its current
    # single-chat morning behaviour unchanged.

    supports_pregeneration: bool = False

    def list_eligible_chat_ids(
        self, after_chat_id=None, limit: int = 50,
    ) -> list[int]:
        """Chat ids eligible for the daily send, keyset-paginated.

        Returns up to ``limit`` ids greater than
        ``after_chat_id`` (from the start when None), ascending.
        Blocked users are excluded. Default: nobody (Sheets).
        """
        return []

    def get_pregenerated(self, chat_id, date_str: str) -> dict | None:
        """Stored pre-generated content for one user/day, or None.

        Dict keys: chat_id, date, exercise_text, pending_context
        (Friday context update, applied at send time), word,
        word_message, status ("ready" / "sent" / "failed"),
        error_message. Default: None (Sheets).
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
        no-op (Sheets).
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
        Default: no-op (Sheets).
        """
        return None

    # -- Always-ready next exercise (migration 0010) -------------
    # One stored next exercise per user, generated async after
    # a reply/consumption. Defaults: unsupported (Sheets).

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
    # best-effort). Defaults: unsupported (Sheets keeps the
    # single-chat morning task).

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
    # instance is dropped. Defaults: unsupported (Sheets keeps
    # the in-memory guard only).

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

    # -- Word-of-the-day pool (migration 0011) --------------------
    # 20 shared words generated once at midnight; each user has
    # an index 1..20 that increments per ask and wraps. Defaults:
    # unsupported (Sheets generates on demand as before).

    supports_word_pool: bool = False

    def get_word_pool(self, date_str: str) -> list[dict]:
        """Pool entries for one day [{idx, word, message}], by idx."""
        return []

    def claim_word_pool(self, date_str: str,
                        claimed_by: str = "") -> bool:
        """Atomically claims today's pool generation (0016).

        True when this instance may generate, False when another
        instance holds a fresh claim. Default True (Sheets has
        no pool at all; ensure_word_pool returns before this).
        """
        return True

    def save_word_pool(self, date_str: str, entries: list[dict]) -> None:
        """Replaces one day's pool with ``entries`` (idx assigned
        1..N in order). Default: no-op."""
        return None

    def take_next_pool_word(self, chat_id, date_str: str) -> dict | None:
        """Increments the user's index (wrapping 1..20) and
        returns that pool entry {idx, word, message}, or None
        when the pool/entry is missing. Default: None."""
        return None

    # -- Always-ready next text (migration 0011) ------------------
    # One stored reading text per user, generated async after
    # consumption. Defaults: unsupported (Sheets).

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
    # (Sheets rollback / deploy ahead of migration). Oracle
    # overrides with users-row columns.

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
    # id, so sets survive restarts. Defaults: unsupported
    # (Sheets keeps sessions in process memory).

    supports_flashcard_sessions: bool = False

    def save_flashcard_session(self, chat_id, session_id: str,
                               cards: list[dict]) -> str | None:
        """Stores a card set; returns the session id or None."""
        return None

    def get_flashcard_session(self, chat_id,
                              session_id: str) -> list[dict] | None:
        """Cards of ``session_id`` owned by ``chat_id``, or None."""
        return None

    # -- Context -----------------------------------------------------

    @abstractmethod
    def get_context(self, chat_id=None) -> str:
        """Returns the learning context for ``chat_id``.

        Oracle: common level word list + personal word-list
        blob (never empty: built-in fallback word list).
        Sheets: first context cell (A10), stripped.
        """

    @abstractmethod
    def read_full_context(self, chat_id=None) -> str:
        """Returns the full learning context as a single string."""

    @abstractmethod
    def update_context(self, text: str, chat_id=None) -> None:
        """Adds ``text`` as a new context entry.

        Oracle: appends to the user's personal word-list blob.
        Sheets: appends into the first empty cell from A10.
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

    # -- Conversation mode -------------------------------------------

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
