"""
Oracle Autonomous Database storage backend (multi-user).

Implements :class:`services.storage.StorageService` on the schema
created in deutsch-db (users / context_levels / user_words /
exercises / user_exercises / conversation_sessions /
conversation_messages / subscriptions / payment_events).

Design points (Federico's spec):

- One ``users`` row per Telegram ``chat_id``: status
  (idle/conversation), tier (free/paying/blocked), level, streak,
  last run date. ``ensure_user`` registers a new chat as ``free``
  (called on ``/start`` and defensively on first contact);
  existing users are never reset.
- Context is NOT copied per user: one common context per CEFR
  level (``context_levels``) plus a small personal-words overlay
  (``user_words``, latest 50), merged at prompt time.
- Conversation history is per user (sessions + messages, last 7).
- Tier expiry: ``users.tier_expires_at`` (migration 0002) lets the
  access check expire a paying tier lazily, in one PK read.

Connection handling: python-oracledb in thin mode with the OCI
wallet (mTLS), pool capped at 20 (free-tier DB allows 30
sessions). The pool is created lazily on first use, so importing
this module never touches the network. ``oracledb`` is imported
lazily for the same reason; tests inject a fake pool instead.

Schema ownership: the Deutsch tables live in the ``ADMIN``
schema, while the bot connects as the dedicated ``deutsch_app``
user (CREATE SESSION plus DML grants on the ADMIN tables only).
The queries below use unqualified table names, so every pooled
connection must run ``ALTER SESSION SET CURRENT_SCHEMA=ADMIN``
before use; that is wired as the pool's ``session_callback``
(python-oracledb invokes it whenever it creates a pooled
connection). The schema is configurable via ``ORACLE_DB_SCHEMA``
(non-secret, default ``ADMIN``) in case the tables ever move.
"""
import json
import logging
import re
from datetime import date, datetime, timezone

from services.storage import (
    CONVERSATION_STATUS,
    MAX_CONVERSATION_HISTORY,
    StorageService,
    trim_conversation_history,
)

logger = logging.getLogger(__name__)

# Personal-words overlay cap merged into the level context.
MAX_PERSONAL_WORDS = 50

# Seeded placeholder level contexts start with this prefix; they are
# not real curriculum. They used to read as empty, which silently
# suppressed the daily/ancora exercise (2026-12-14 incident: the
# A1/A2/B1 rows were still placeholders, so get_context returned ""
# and run_morning_task returned without sending anything). Now an
# empty/placeholder/missing common context falls back to the
# built-in default for the level below, with a warning log, so a
# missing DB seed can never silence the bot again. The real
# curriculum lives in context_levels (seeded 2026-12-14); these
# defaults are only a safety net.
_PLACEHOLDER_PREFIX = "TBD:"

DEFAULT_LEVEL_CONTEXTS = {
    "A1": (
        "Contesto di apprendimento — tedesco A1 per italofoni in "
        "Svizzera. Obiettivo: presentarsi, ordinare al bar, fare la "
        "spesa, chiedere indicazioni, parlare di orari, famiglia, "
        "lavoro e tempo libero. Grammatica: presente (sein, haben, "
        "modali frequenti), verbo in seconda posizione, domande con "
        "wer/was/wo/woher/wann/wie viel, articoli der/die/das e "
        "ein/eine, accusativo di base, negazione nicht/kein, numeri "
        "e ore. Situazioni: caffè e panetteria (Ich hätte gern "
        "einen Kaffee, bitte), biglietto SBB e Gleis, Gemeinde e "
        "permesso, Krankenkasse di base. Evitare genitivo, "
        "Konjunktiv, Passiv e subordinate complesse; frasi brevi, "
        "una informazione per frase. In Svizzera si scrive ss "
        "invece di ß."
    ),
    "A2": (
        "Contesto di apprendimento — tedesco A2 per italofoni in "
        "Svizzera. Obiettivo: gestire in autonomia lavoro, casa, "
        "salute, uffici e trasporti; raccontare il passato e "
        "progetti futuri; traguardo fide/permesso C (A2 orale). "
        "Grammatica: Perfekt con haben/sein, Präteritum di "
        "sein/haben/modali, würde gern/könnte, subordinate con "
        "weil/dass/wenn/als (verbo in fondo), dativo con "
        "mit/nach/von/zu/bei, comparativo, verbi con preposizione "
        "(warten auf, sich freuen auf). Situazioni svizzere: "
        "Gemeinde (Anmeldung, permesso), Krankenkasse (Franchise, "
        "Termin vereinbaren), affitto (Nebenkosten, Mängel "
        "melden), SBB/ZVV (Halbtax, Verspätung), lavoro (sich "
        "krank melden, Ferien beantragen). Evitare Konjunktiv II "
        "completo, Passiv articolato e lessico specialistico; "
        "spiegare in italiano, produrre in tedesco."
    ),
    "B1": (
        "Contesto di apprendimento — tedesco B1 per italofoni in "
        "Svizzera. Obiettivo: autonomia in vita e lavoro, opinioni "
        "con ragioni, imprevisti e reclami, testi chiari su temi "
        "familiari; traguardo B1 per permesso C anticipato / "
        "naturalizzazione. Grammatica: Konjunktiv II (wenn... "
        "hätte, würde), Passiv presente/passato, frasi relative, "
        "obwohl/während/bevor, genitivo frequente, verbi con "
        "preposizione e darauf/davon. Temi: lavoro e Bewerbung, "
        "Steuererklärung, Krankenkasse e Hausarztmodell, "
        "Mietrecht di base, opinioni (einerseits/andererseits, "
        "meiner Meinung nach). Evitare Konjunktiv I formale e "
        "stile burocratico denso."
    ),
}


def default_level_context(level: str) -> str:
    """Built-in fallback context for ``level`` (A2 if unknown)."""
    return DEFAULT_LEVEL_CONTEXTS.get(
        (level or "").strip().upper(), DEFAULT_LEVEL_CONTEXTS["A2"]
    )

# Default schema owning the Deutsch tables (see module docstring).
DEFAULT_SCHEMA = "ADMIN"

# Oracle unquoted identifier. The schema name goes into an ALTER
# SESSION statement, which cannot take a bind variable, so it is
# validated strictly instead of interpolated unchecked.
_SCHEMA_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_$#]*$")


def _normalise_schema(schema) -> str:
    """Validates/normalises the CURRENT_SCHEMA value.

    ``None`` means the default (``ADMIN``); an empty string
    disables the ALTER SESSION (tables owned by the connecting
    user). Anything else must be a plain Oracle identifier.
    """
    if schema is None:
        return DEFAULT_SCHEMA
    value = str(schema).strip().upper()
    if not value:
        return ""
    if not _SCHEMA_RE.match(value):
        raise ValueError(f"Invalid Oracle schema name: {schema!r}")
    return value


def _text(value) -> str:
    """Normalises a DB text/CLOB value to str ('' for None)."""
    if value is None:
        return ""
    read = getattr(value, "read", None)
    if callable(read):  # oracledb LOB
        value = read()
    return str(value)


class OracleStorage(StorageService):
    """StorageService backed by Oracle Autonomous Database."""

    def __init__(
        self,
        user: str = "",
        password: str = "",
        dsn: str = "",
        wallet_dir: str = "",
        wallet_password: str = "",
        pool_max: int = 10,
        default_chat_id: int | str | None = None,
        pool_factory=None,
        schema: str | None = None,
    ):
        self._user = user
        self._password = password
        self._dsn = dsn
        self._wallet_dir = wallet_dir
        self._wallet_password = wallet_password
        # Schema owning the tables (ORACLE_DB_SCHEMA, non-secret,
        # default ADMIN); see module docstring.
        self._schema = _normalise_schema(schema)
        # Free-tier ADB allows 30 sessions total; stay well under.
        self._pool_max = max(1, min(int(pool_max or 10), 20))
        self._default_chat_id = default_chat_id
        self._pool_factory = pool_factory
        self._pool = None

    # -- connection plumbing ------------------------------------------

    def _session_callback(self, connection, requested_tag=None) -> None:
        """Pool session init: point unqualified names at the schema
        that owns the tables.

        python-oracledb calls this whenever it creates a new
        pooled connection (and when a requested tag does not
        match), so every connection the pool hands out has run
        ``ALTER SESSION SET CURRENT_SCHEMA=<schema>``. Without
        it, ``deutsch_app`` (DML grants on the ADMIN tables, no
        tables of its own) cannot resolve the unqualified table
        names used by every query here. No secrets involved: the
        schema name is non-secret configuration.
        """
        if not self._schema:
            return
        cursor = connection.cursor()
        try:
            cursor.execute(
                f"ALTER SESSION SET CURRENT_SCHEMA={self._schema}"
            )
        finally:
            cursor.close()

    def _get_pool(self):
        if self._pool is None:
            if self._pool_factory is not None:
                self._pool = self._pool_factory()
            else:
                import oracledb  # lazy: thin mode, wallet mTLS

                kwargs = dict(
                    user=self._user,
                    password=self._password,
                    dsn=self._dsn,
                    min=1,
                    max=self._pool_max,
                    increment=1,
                    # Runs ALTER SESSION SET CURRENT_SCHEMA=...
                    # on each new pooled connection (tables live
                    # in ADMIN, bot connects as deutsch_app).
                    session_callback=self._session_callback,
                )
                if self._wallet_dir:
                    kwargs["config_dir"] = self._wallet_dir
                    kwargs["wallet_location"] = self._wallet_dir
                if self._wallet_password:
                    kwargs["wallet_password"] = self._wallet_password
                self._pool = oracledb.create_pool(**kwargs)
                logger.info(
                    "Oracle connection pool created (max %d, "
                    "current_schema %s).",
                    self._pool_max, self._schema or "(connecting user)",
                )
        return self._pool

    def close(self) -> None:
        if self._pool is not None:
            try:
                self._pool.close()
            finally:
                self._pool = None

    def _query_one(self, sql: str, params: dict):
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                return cur.fetchone()
            finally:
                cur.close()
        finally:
            pool.release(conn)

    def _query_all(self, sql: str, params: dict) -> list:
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                return cur.fetchall()
            finally:
                cur.close()
        finally:
            pool.release(conn)

    def _write(self, sql: str, params: dict) -> None:
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
        finally:
            pool.release(conn)

    def _resolve_chat_id(self, chat_id) -> int | None:
        value = chat_id if chat_id is not None else self._default_chat_id
        if value is None or str(value).strip() == "":
            return None
        return int(value)

    def _require_chat_id(self, chat_id) -> int:
        resolved = self._resolve_chat_id(chat_id)
        if resolved is None:
            raise ValueError(
                "chat_id is required for Oracle storage "
                "(no default chat configured)"
            )
        return resolved

    # -- user registration / tier --------------------------------------

    def ensure_user(self, chat_id, username=None, first_name=None) -> bool:
        """Registers ``chat_id`` as a free user if new.

        Idempotent: an existing user keeps tier/status/streak; only
        last_seen (and username/first_name when provided) refresh.
        Returns True when a new row was created.
        """
        cid = self._require_chat_id(chat_id)
        row = self._query_one(
            "SELECT chat_id FROM users WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        if row is not None:
            self._write(
                "UPDATE users SET last_seen_at = SYSTIMESTAMP, "
                "username = COALESCE(:username, username), "
                "first_name = COALESCE(:first_name, first_name), "
                "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
                {"chat_id": cid, "username": username,
                 "first_name": first_name},
            )
            return False
        try:
            self._write(
                "INSERT INTO users (chat_id, username, first_name, tier, status) "
                "VALUES (:chat_id, :username, :first_name, 'free', 'idle')",
                {"chat_id": cid, "username": username,
                 "first_name": first_name},
            )
        except Exception:
            # Concurrent first contact may have inserted the row.
            row = self._query_one(
                "SELECT chat_id FROM users WHERE chat_id = :chat_id",
                {"chat_id": cid},
            )
            if row is not None:
                return False
            raise
        logger.info("Registered new free user chat_id=%s.", cid)
        return True

    def get_user_tier(self, chat_id) -> str:
        """Tier for ``chat_id``: free/paying/blocked.

        Unknown chats are free (registration happens on /start /
        first contact). A paying tier past ``tier_expires_at``
        reads as free (lazy expiry; renewal updates the row).
        """
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return "free"
        row = self._query_one(
            "SELECT tier, tier_expires_at FROM users WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        if row is None:
            return "free"
        tier = _text(row[0]).strip().lower() or "free"
        expires_at = row[1] if len(row) > 1 else None
        if tier == "paying" and expires_at is not None:
            if isinstance(expires_at, str):
                try:
                    expires_at = datetime.fromisoformat(expires_at)
                except ValueError:
                    expires_at = None
            if isinstance(expires_at, datetime):
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if expires_at <= datetime.now(timezone.utc):
                    return "free"
        return tier if tier in ("free", "paying", "blocked") else "free"

    def _level_for(self, cid: int) -> str:
        row = self._query_one(
            "SELECT level_code FROM users WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        return _text(row[0]).strip() if row else "A1"

    # -- Context --------------------------------------------------------

    def _merged_context(self, cid: int) -> str:
        level = self._level_for(cid)
        row = self._query_one(
            "SELECT context_text FROM context_levels "
            "WHERE level_code = :level_code",
            {"level_code": level},
        )
        common = _text(row[0]).strip() if row else ""
        if not common or common.startswith(_PLACEHOLDER_PREFIX):
            # Never return an empty learning context: an empty
            # context used to make run_morning_task skip sending
            # the exercise silently. Fall back to the built-in
            # default for this level and say so in the log.
            logger.warning(
                "Common learning context for level %s is %s in "
                "context_levels; using built-in default context. "
                "Seed context_levels to restore the full curriculum.",
                level,
                "a placeholder" if common else "empty/missing",
            )
            common = default_level_context(level)
        words = self._query_all(
            "SELECT word, translation FROM user_words "
            "WHERE chat_id = :chat_id "
            "ORDER BY added_at DESC, word_id DESC "
            "FETCH FIRST :limit ROWS ONLY",
            {"chat_id": cid, "limit": MAX_PERSONAL_WORDS},
        )
        parts = [common] if common else []
        if words:
            lines = []
            for word, translation in words:
                word = _text(word).strip()
                translation = _text(translation).strip()
                lines.append(f"- {word} — {translation}" if translation
                             else f"- {word}")
            parts.append("Parole personali:\n" + "\n".join(lines))
        return "\n\n".join(parts)

    def get_context(self, chat_id=None) -> str:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return ""
        self.ensure_user(cid)
        return self._merged_context(cid)

    def read_full_context(self, chat_id=None) -> str:
        return self.get_context(chat_id)

    def update_context(self, text: str, chat_id=None) -> None:
        """Appends to the COMMON context of the user's level.

        There is deliberately no full per-user context; the Friday
        summary update therefore extends the shared level context
        (version bumped). Personal additions belong in user_words.
        """
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        level = self._level_for(cid)
        row = self._query_one(
            "SELECT context_text FROM context_levels "
            "WHERE level_code = :level_code",
            {"level_code": level},
        )
        existing = _text(row[0]).strip() if row else ""
        if existing.startswith(_PLACEHOLDER_PREFIX):
            existing = ""
        merged = (existing + "\n" + text).strip() if existing else text
        self._write(
            "UPDATE context_levels SET context_text = :context_text, "
            "version = version + 1, updated_at = SYSTIMESTAMP "
            "WHERE level_code = :level_code",
            {"context_text": merged, "level_code": level},
        )

    def replace_context(self, text: str, chat_id=None) -> None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        level = self._level_for(cid)
        self._write(
            "UPDATE context_levels SET context_text = :context_text, "
            "version = version + 1, updated_at = SYSTIMESTAMP "
            "WHERE level_code = :level_code",
            {"context_text": text, "level_code": level},
        )

    # -- Exercise ---------------------------------------------------------

    def get_exercise(self, chat_id=None) -> str:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return ""
        self.ensure_user(cid)
        row = self._query_one(
            "SELECT ue.custom_content, e.content FROM user_exercises ue "
            "LEFT JOIN exercises e ON e.exercise_id = ue.exercise_id "
            "WHERE ue.chat_id = :chat_id "
            "ORDER BY ue.sent_at DESC, ue.user_exercise_id DESC "
            "FETCH FIRST 1 ROWS ONLY",
            {"chat_id": cid},
        )
        if row is not None:
            content = _text(row[0]).strip() or _text(row[1]).strip()
            if content:
                return content
        row = self._query_one(
            "SELECT e.content FROM users u "
            "JOIN exercises e ON e.exercise_id = u.current_exercise_id "
            "WHERE u.chat_id = :chat_id",
            {"chat_id": cid},
        )
        return _text(row[0]).strip() if row else ""

    def update_exercise(self, text: str, chat_id=None) -> None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        self._write(
            "INSERT INTO user_exercises (chat_id, custom_content) "
            "VALUES (:chat_id, :custom_content)",
            {"chat_id": cid, "custom_content": text},
        )

    # -- Streak / daily routine ------------------------------------------

    def get_streak(self, chat_id=None) -> tuple[int, int]:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return (0, 0)
        self.ensure_user(cid)
        row = self._query_one(
            "SELECT streak, max_streak FROM users WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        if row is None:
            return (0, 0)
        return (int(row[0] or 0), int(row[1] or 0))

    def update_streak(self, streak: int, max_streak: int, chat_id=None) -> None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        self._write(
            "UPDATE users SET streak = :streak, max_streak = :max_streak, "
            "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
            {"chat_id": cid, "streak": int(streak),
             "max_streak": int(max_streak)},
        )

    def get_last_run_date(self, chat_id=None) -> str | None:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return None
        self.ensure_user(cid)
        row = self._query_one(
            "SELECT last_run_date FROM users WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        if row is None or row[0] is None:
            return None
        value = row[0]
        if isinstance(value, (datetime, date)):
            return value.strftime("%Y-%m-%d")
        return _text(value).strip() or None

    def update_last_run_date(self, date_str: str, chat_id=None) -> None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        self._write(
            "UPDATE users SET last_run_date = "
            "TO_DATE(:date_str, 'YYYY-MM-DD'), "
            "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
            {"chat_id": cid, "date_str": date_str},
        )

    # -- Conversation mode -------------------------------------------------

    def get_conversation_status(self, chat_id) -> str:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        row = self._query_one(
            "SELECT status FROM users WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        status = _text(row[0]).strip().lower() if row else "idle"
        return CONVERSATION_STATUS if status == "conversation" else ""

    def _active_session_id(self, cur, cid: int):
        cur.execute(
            "SELECT session_id FROM conversation_sessions "
            "WHERE chat_id = :chat_id AND status = 'active' "
            "ORDER BY session_id DESC FETCH FIRST 1 ROWS ONLY",
            {"chat_id": cid},
        )
        row = cur.fetchone()
        return row[0] if row else None

    def set_conversation_status(self, chat_id, status: str) -> None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        db_status = (
            "conversation" if status == CONVERSATION_STATUS else "idle"
        )
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                cur.execute(
                    "UPDATE users SET status = :status, "
                    "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
                    {"chat_id": cid, "status": db_status},
                )
                if db_status == "conversation":
                    if self._active_session_id(cur, cid) is None:
                        cur.execute(
                            "INSERT INTO conversation_sessions (chat_id) "
                            "VALUES (:chat_id)",
                            {"chat_id": cid},
                        )
                else:
                    cur.execute(
                        "UPDATE conversation_sessions "
                        "SET status = 'ended', ended_at = SYSTIMESTAMP "
                        "WHERE chat_id = :chat_id AND status = 'active'",
                        {"chat_id": cid},
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
        finally:
            pool.release(conn)

    def get_conversation_history(self, chat_id) -> list[dict]:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                session_id = self._active_session_id(cur, cid)
                if session_id is None:
                    return []
                cur.execute(
                    "SELECT content, role FROM conversation_messages "
                    "WHERE session_id = :session_id "
                    "ORDER BY message_id DESC FETCH FIRST :limit ROWS ONLY",
                    {"session_id": session_id,
                     "limit": MAX_CONVERSATION_HISTORY},
                )
                rows = cur.fetchall()
            finally:
                cur.close()
        finally:
            pool.release(conn)
        messages = []
        for content, role in reversed(rows):
            raw = _text(content)
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                messages.append(parsed)
            else:
                messages.append({"role": _text(role), "text": raw})
        return trim_conversation_history(messages)

    def set_conversation_history(self, chat_id, messages: list[dict]) -> None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        trimmed = trim_conversation_history(messages)
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                session_id = self._active_session_id(cur, cid)
                if not trimmed:
                    if session_id is not None:
                        cur.execute(
                            "DELETE FROM conversation_messages "
                            "WHERE session_id = :session_id",
                            {"session_id": session_id},
                        )
                    conn.commit()
                    return
                if session_id is None:
                    scenario = None
                    for message in trimmed:
                        if message.get("role") == "scenario":
                            scenario = str(message.get("text") or "")[:200]
                            break
                    cur.execute(
                        "INSERT INTO conversation_sessions "
                        "(chat_id, scenario) VALUES (:chat_id, :scenario)",
                        {"chat_id": cid, "scenario": scenario},
                    )
                    session_id = self._active_session_id(cur, cid)
                cur.execute(
                    "DELETE FROM conversation_messages "
                    "WHERE session_id = :session_id",
                    {"session_id": session_id},
                )
                for message in trimmed:
                    role = str(message.get("role") or "user")
                    # Schema allows user/assistant/system; the
                    # scenario intro is stored as system, full dict
                    # preserved as JSON in content.
                    db_role = role if role in ("user", "assistant") else "system"
                    cur.execute(
                        "INSERT INTO conversation_messages "
                        "(session_id, chat_id, role, content) VALUES "
                        "(:session_id, :chat_id, :role, :content)",
                        {
                            "session_id": session_id,
                            "chat_id": cid,
                            "role": db_role,
                            "content": json.dumps(message, ensure_ascii=False),
                        },
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
        finally:
            pool.release(conn)
