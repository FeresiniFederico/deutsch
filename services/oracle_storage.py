"""
Oracle Autonomous Database storage backend (multi-user).

Implements :class:`services.storage.StorageService` on the schema
created in deutsch-db (users / context_levels / exercises /
user_exercises / conversation_sessions /
conversation_messages / subscriptions / payment_events).

Design points (Federico's spec):

- One ``users`` row per Telegram ``chat_id``: status
  (idle/conversation), tier (free/paying/blocked), level, streak,
  last run date. ``ensure_user`` registers a new chat as ``free``
  (called on ``/start`` and defensively on first contact);
  existing users are never reset.
- Context is only word lists, each a single string: one common
  word list per CEFR level (``context_levels.context_text``)
  plus the user's own word-list blob
  (``users.personal_context``, CLOB, no length cap in code),
  merged at prompt time. There is no row per word: the legacy
  ``user_words`` table is deprecated (retained in the schema
  for a possible future per-word mastery feature) and is
  neither read nor written by this code.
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
from datetime import date, datetime, timedelta, timezone

from services.storage import (
    CONVERSATION_STATUS,
    MODE_STATUSES,
    LessonsUnavailableError,
    PersonalWordsUnavailableError,
    MAX_CONVERSATION_HISTORY,
    StorageService,
    trim_conversation_history,
)

logger = logging.getLogger(__name__)

# Seeded placeholder level contexts start with this prefix; they
# are not a real word list. They used to read as empty, which
# silently suppressed the daily/ancora exercise (2026-12-14
# incident: the A1/A2/B1 rows were still placeholders, so
# get_context returned "" and run_morning_task returned without
# sending anything). Now an empty/placeholder/missing common
# word list falls back to the built-in default word list for
# the level below, with a warning log, so a missing DB seed can
# never silence the bot again. The real word lists live in
# context_levels; these defaults are only a safety net.
_PLACEHOLDER_PREFIX = "TBD:"

DEFAULT_LEVEL_WORD_LISTS = {
    "A1": (
        "Parole A1:\n"
        "- hallo — ciao\n- danke — grazie\n- bitte — prego/per favore\n"
        "- ja — sì\n- nein — no\n- der Mann — l'uomo\n"
        "- die Frau — la donna\n- das Kind — il bambino\n"
        "- der Kaffee — il caffè\n- das Wasser — l'acqua\n"
        "- das Brot — il pane\n- der Bahnhof — la stazione\n"
        "- der Zug — il treno\n- die Stadt — la città\n"
        "- das Haus — la casa\n- die Arbeit — il lavoro\n"
        "- der Tag — il giorno\n- die Zeit — il tempo\n"
        "- heute — oggi\n- morgen — domani\n- gestern — ieri\n"
        "- gut — bene/buono\n- gross — grande\n- klein — piccolo\n"
        "- neu — nuovo\n- alt — vecchio\n- gehen — andare\n"
        "- kommen — venire\n- haben — avere\n- sein — essere\n"
        "- machen — fare\n- sprechen — parlare\n- wohnen — abitare\n"
        "- kaufen — comprare\n- essen — mangiare\n"
        "- trinken — bere\n- lernen — imparare\n"
        "- der Preis — il prezzo\n- links — a sinistra\n"
        "- rechts — a destra"
    ),
    "A2": (
        "Parole A2:\n"
        "- der Termin — l'appuntamento\n- die Gemeinde — il comune\n"
        "- die Krankenkasse — la cassa malati\n"
        "- die Wohnung — l'appartamento\n- die Miete — l'affitto\n"
        "- der Vertrag — il contratto\n- die Rechnung — la fattura\n"
        "- die Verspätung — il ritardo\n- das Gleis — il binario\n"
        "- die Fahrkarte — il biglietto\n- der Urlaub — le vacanze\n"
        "- das Wetter — il tempo (meteo)\n- der Arzt — il medico\n"
        "- die Schmerzen — i dolori\n- gesund — sano\n"
        "- krank — malato\n- müde — stanco\n- wichtig — importante\n"
        "- möglich — possibile\n- zuerst — prima\n"
        "- danach — dopo\n- weil — perché\n- dass — che\n"
        "- wenn — se/quando\n- aber — ma\n- oder — oppure\n"
        "- vereinbaren — fissare (un appuntamento)\n"
        "- beantragen — richiedere\n- melden — segnalare\n"
        "- warten auf — aspettare\n- sich freuen auf — non vedere l'ora di\n"
        "- sich krank melden — dichiararsi malato\n"
        "- umziehen — traslocare\n- reparieren — riparare\n"
        "- erklären — spiegare\n- verstehen — capire\n"
        "- der Chef — il capo\n- die Kollegin — la collega\n"
        "- das Büro — l'ufficio\n- die Besprechung — la riunione"
    ),
    "B1": (
        "Parole B1:\n"
        "- die Erfahrung — l'esperienza\n- die Meinung — l'opinione\n"
        "- der Grund — il motivo\n- die Entscheidung — la decisione\n"
        "- die Bewerbung — la candidatura\n"
        "- die Steuererklärung — la dichiarazione dei redditi\n"
        "- die Versicherung — l'assicurazione\n"
        "- der Hausarzt — il medico di base\n"
        "- die Nebenkosten — le spese accessorie\n"
        "- der Schaden — il danno\n- der Vorteil — il vantaggio\n"
        "- der Nachteil — lo svantaggio\n- die Umwelt — l'ambiente\n"
        "- die Zukunft — il futuro\n- die Verantwortung — la responsabilità\n"
        "- obwohl — sebbene\n- während — mentre\n- bevor — prima che\n"
        "- deshalb — perciò\n- trotzdem — tuttavia\n"
        "- einerseits — da un lato\n- andererseits — dall'altro lato\n"
        "- meiner Meinung nach — secondo me\n"
        "- entscheiden — decidere\n- vorschlagen — proporre\n"
        "- beschweren (sich) — lamentarsi\n"
        "- vermeiden — evitare\n- erreichen — raggiungere\n"
        "- teilnehmen an — partecipare a\n"
        "- abhängen von — dipendere da\n- achten auf — fare attenzione a\n"
        "- sich kümmern um — occuparsi di\n"
        "- notwendig — necessario\n- wahrscheinlich — probabile\n"
        "- regelmässig — regolare\n- beruflich — professionale\n"
        "- schriftlich — per iscritto\n- mündlich — orale\n"
        "- der Antrag — la domanda/modulo\n- die Frist — la scadenza"
    ),
}


def default_level_context(level: str) -> str:
    """Built-in fallback word list for ``level`` (A1 if unknown)."""
    return DEFAULT_LEVEL_WORD_LISTS.get(
        (level or "").strip().upper(), DEFAULT_LEVEL_WORD_LISTS["A1"]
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


def _json_value(value):
    """Normalises a DB JSON value to the parsed Python object.

    python-oracledb >= 2.0 fetches CLOB/VARCHAR2 columns carrying
    an ``IS JSON`` check constraint (lesson_exercises.payload,
    lesson_attempt_sessions.exercise_ids, migration 0017;
    personal_word_wizard.payload, migration 0018) already
    decoded as dict/list. Stringifying that with _text() produces
    a Python repr (single quotes), which json.loads then rejects
    -- the live "esercizio non è valido" bug. Plain CLOB JSON
    without the constraint (flashcard_sessions.cards_json) still
    arrives as str/LOB and is parsed here. Raises ValueError on
    malformed JSON text, like json.loads.
    """
    if isinstance(value, (dict, list)):
        return value
    return json.loads(_text(value))


def _payload_value(value):
    """Exercise payload as dict when decodable, else raw text.

    Malformed stored JSON is returned unparsed so the lesson
    engine's parse_payload raises LessonPayloadError and the
    handler shows its visible Italian message, instead of a raw
    ValueError escaping storage.
    """
    try:
        return _json_value(value)
    except ValueError:
        return _text(value)


def _is_unique_violation(exc: Exception) -> bool:
    """True for ORA-00001 (unique constraint violated).

    python-oracledb exposes the Oracle error code on
    ``exc.args[0].code``; fall back to the message text so test
    doubles and older drivers still classify correctly.
    """
    args = getattr(exc, "args", ())
    if args:
        code = getattr(args[0], "code", None)
        if code == 1:
            return True
    return "ORA-00001" in str(exc)


def _is_missing_table(exc: Exception) -> bool:
    """True for ORA-00942 (table or view does not exist)."""
    args = getattr(exc, "args", ())
    if args and getattr(args[0], "code", None) == 942:
        return True
    return "ORA-00942" in str(exc)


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
        # Free-tier ADB allows 30 sessions total; cap at 12 so two
        # instances stay under it (24) even if ORACLE_POOL_MAX is
        # misconfigured, leaving headroom for admin sessions.
        self._pool_max = max(1, min(int(pool_max or 10), 12))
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

    def _write(self, sql: str, params: dict) -> int:
        """Executes one write + commit; returns rowcount."""
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql, params)
                rowcount = getattr(cur, "rowcount", 0) or 0
                conn.commit()
                return rowcount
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
            self._ensure_sent_daily_row(cid)
            return False
        try:
            self._write(
                "INSERT INTO users (chat_id, username, first_name, tier, "
                "status, personal_context, role_code) VALUES (:chat_id, "
                ":username, :first_name, 'free', 'idle', NULL, 'user')",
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
                self._ensure_sent_daily_row(cid)
                return False
            raise
        self._ensure_sent_daily_row(cid)
        logger.info("Registered new free user chat_id=%s.", cid)
        return True

    def _ensure_sent_daily_row(self, cid: int) -> None:
        """Inserts the sent_daily claim row if missing.

        Best-effort: deploying ahead of migration 0014 must
        not break registration; the sweeper backfills rows
        (ensure_sent_daily_rows) once the table exists.
        """
        try:
            self._write(
                "INSERT INTO sent_daily (chat_id) "
                "SELECT :chat_id FROM dual WHERE NOT EXISTS "
                "(SELECT 1 FROM sent_daily "
                "WHERE chat_id = :chat_id)",
                {"chat_id": cid},
            )
        except Exception as e:
            logger.warning(
                "Could not ensure sent_daily row for chat %s: %s",
                cid, e,
            )

    def is_user_registered(self, chat_id) -> bool:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return False
        return self._query_one(
            "SELECT chat_id FROM users WHERE chat_id = :chat_id",
            {"chat_id": cid},
        ) is not None

    def is_registration_open(self) -> bool:
        """DB-persistent guard shared by both instances.

        Missing row/table (deploy ahead of migration 0021)
        means open, preserving current behaviour.
        """
        try:
            row = self._query_one(
                "SELECT setting_value FROM app_settings "
                "WHERE setting_key = 'registration_open'", {},
            )
        except Exception as e:
            logger.warning(
                "Registration guard unreadable, assuming open: %s", e)
            return True
        return row is None or str(row[0]).lower() not in (
            "0", "false", "off", "closed")

    def set_registration_open(self, open_: bool) -> bool:
        previous = self.is_registration_open()
        value = "true" if open_ else "false"
        self._write(
            "MERGE INTO app_settings s USING "
            "(SELECT 'registration_open' k FROM dual) src "
            "ON (s.setting_key = src.k) "
            "WHEN MATCHED THEN UPDATE SET "
            "setting_value = :setting_value, "
            "updated_at = SYSTIMESTAMP "
            "WHEN NOT MATCHED THEN INSERT "
            "(setting_key, setting_value) "
            "VALUES ('registration_open', :setting_value)",
            {"setting_value": value},
        )
        if self.is_registration_open() is not bool(open_):
            raise RuntimeError(
                "registration guard write did not read back")
        return previous

    def record_prompt_warning(self, chat_id, source: str,
                              warning_level: int, context: str,
                              reply: str) -> None:
        """Stores one >=4 warning (migration 0022 table).

        Raises when the table is missing (deploy ahead of the
        migration); services/warnings.py logs it and the
        customer reply is unaffected.
        """
        self._write(
            "INSERT INTO prompt_warnings "
            "(chat_id, source, warning_level, context_text, "
            "reply_text) VALUES (:chat_id, :source, "
            ":warning_level, :context_text, :reply_text)",
            {
                "chat_id": self._require_chat_id(chat_id),
                "source": str(source)[:32],
                "warning_level": int(warning_level),
                "context_text": context or "",
                "reply_text": reply or "",
            },
        )

    def list_prompt_warnings(self, limit: int = 500) -> list[dict]:
        """Newest stored warnings first, capped for the export."""
        limit = max(1, min(500, int(limit)))
        rows = self._query_all(
            "SELECT warning_id, chat_id, source, warning_level, "
            "context_text, reply_text, created_at FROM ("
            "SELECT * FROM prompt_warnings "
            "ORDER BY created_at DESC, warning_id DESC) "
            "WHERE ROWNUM <= :limit",
            {"limit": limit},
        )
        return [{
            "warning_id": row[0], "chat_id": row[1],
            "source": row[2], "warning_level": row[3],
            "context_text": _text(row[4]),
            "reply_text": _text(row[5]),
            "created_at": row[6],
        } for row in rows]

    def apply_subscription_event(
        self, *, provider, event_id, event_type, chat_id=None,
        plan=None, status="active", tier=None,
        external_subscription_id=None, provider_customer_id=None,
        amount_minor=None, currency=None, period_end=None,
        payload=None,
    ) -> str:
        """One Stripe webhook event -> DB, atomically.

        payment_events(provider, external_id) is unique (migration
        0002), so a redelivered event inserts nothing and returns
        "duplicate" without touching tier twice. The user is
        resolved from chat_id (checkout metadata) or, for
        renewals/cancels, from the stored subscription/customer
        id. Tier/plan/period-end mirror onto users for the
        one-PK-read access check. Raises on DB errors (incl.
        migration 0019 not applied yet) so the webhook answers
        500 and Stripe retries instead of losing the payment.
        """
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                cid = chat_id
                if cid is None and (external_subscription_id
                                    or provider_customer_id):
                    cur.execute(
                        "SELECT chat_id FROM subscriptions WHERE "
                        "provider = :provider AND ("
                        "external_id = :sub_id OR "
                        "provider_customer_id = :cust_id) "
                        "FETCH FIRST 1 ROW ONLY",
                        {"provider": provider,
                         "sub_id": external_subscription_id,
                         "cust_id": provider_customer_id})
                    row = cur.fetchone()
                    cid = int(row[0]) if row else None
                if cid is None:
                    logger.warning(
                        "Payment event %s (%s) has no resolvable user; "
                        "recorded without tier change.",
                        event_id, event_type)
                else:
                    cur.execute(
                        "INSERT INTO users (chat_id, tier, status, "
                        "role_code) SELECT :chat_id, 'free', 'idle', "
                        "'user' FROM dual WHERE NOT EXISTS "
                        "(SELECT 1 FROM users WHERE chat_id = :chat_id)",
                        {"chat_id": cid})
                try:
                    cur.execute(
                        "INSERT INTO payment_events (chat_id, provider, "
                        "event_type, external_id, amount_minor, currency, "
                        "paid_at, status, payload) VALUES (:chat_id, "
                        ":provider, :event_type, :external_id, "
                        ":amount_minor, :currency, SYSTIMESTAMP, "
                        ":status, :payload)",
                        {"chat_id": cid, "provider": provider,
                         "event_type": event_type,
                         "external_id": event_id,
                         "amount_minor": amount_minor,
                         "currency": currency,
                         "status": ("succeeded" if tier == "paying"
                                    else "pending"),
                         "payload": json.dumps(payload or {})})
                except Exception as exc:
                    if "ORA-00001" in str(exc):
                        conn.rollback()
                        return "duplicate"
                    raise
                if cid is not None and external_subscription_id:
                    cur.execute(
                        "MERGE INTO subscriptions s USING (SELECT "
                        ":chat_id chat_id, :provider provider, "
                        ":external_id external_id FROM dual) src "
                        "ON (s.provider = src.provider AND "
                        "s.external_id = src.external_id) "
                        "WHEN MATCHED THEN UPDATE SET "
                        "s.status = :status, s.plan_code = "
                        "COALESCE(:plan, s.plan_code), "
                        "s.provider_customer_id = COALESCE("
                        ":cust_id, s.provider_customer_id), "
                        "s.amount_minor = COALESCE(:amount_minor, "
                        "s.amount_minor), s.currency = COALESCE("
                        ":currency, s.currency), "
                        "s.current_period_end = COALESCE(:period_end, "
                        "s.current_period_end), s.next_charge_at = "
                        "COALESCE(:period_end, s.next_charge_at), "
                        "s.last_payment_at = CASE WHEN :tier = 'paying' "
                        "THEN SYSTIMESTAMP ELSE s.last_payment_at END, "
                        "s.cancelled_at = CASE WHEN :status = 'cancelled' "
                        "THEN SYSTIMESTAMP ELSE s.cancelled_at END, "
                        "s.updated_at = SYSTIMESTAMP "
                        "WHEN NOT MATCHED THEN INSERT (chat_id, provider, "
                        "status, external_id, provider_customer_id, "
                        "plan_code, amount_minor, currency, "
                        "current_period_end, next_charge_at, "
                        "last_payment_at) VALUES (src.chat_id, "
                        "src.provider, :status, src.external_id, "
                        ":cust_id, :plan, :amount_minor, :currency, "
                        ":period_end, :period_end, CASE WHEN "
                        ":tier = 'paying' THEN SYSTIMESTAMP END)",
                        {"chat_id": cid, "provider": provider,
                         "external_id": external_subscription_id,
                         "status": status, "plan": plan,
                         "cust_id": provider_customer_id,
                         "amount_minor": amount_minor,
                         "currency": currency,
                         "period_end": period_end, "tier": tier})
                if cid is not None and tier is not None:
                    cur.execute(
                        "UPDATE users SET tier = :tier, plan_code = "
                        "CASE WHEN :tier = 'paying' THEN "
                        "COALESCE(:plan, plan_code) ELSE 'free' END, "
                        "tier_expires_at = CASE WHEN :tier = 'paying' "
                        "THEN COALESCE(:period_end, tier_expires_at) "
                        "ELSE NULL END, updated_at = SYSTIMESTAMP "
                        "WHERE chat_id = :chat_id AND tier <> 'blocked'",
                        {"tier": tier, "plan": plan,
                         "period_end": period_end, "chat_id": cid})
                conn.commit()
                return "applied"
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
        finally:
            pool.release(conn)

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

    def get_user_role_value(self, chat_id) -> int:
        """``roles.role_value`` for the chat (user=100, admin=9999).

        Unknown chats return 0. DB errors propagate to the
        caller; /logs treats them as denial (fail closed).
        Registration defaults new users to role_code='user'
        (also the DB column default, migration 0008).
        """
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return 0
        row = self._query_one(
            "SELECT r.role_value FROM users u "
            "JOIN roles r ON r.role_code = u.role_code "
            "WHERE u.chat_id = :chat_id",
            {"chat_id": cid},
        )
        if row is None or row[0] is None:
            return 0
        return int(row[0])

    def list_admin_chat_ids(self) -> list[int]:
        """Chats whose DB role reaches admin (command-menu scope).

        Display only: /logs authorization re-checks the role per
        call. Errors propagate; the caller (startup menu setup)
        treats them as best-effort.
        """
        rows = self._query_all(
            "SELECT u.chat_id FROM users u "
            "JOIN roles r ON r.role_code = u.role_code "
            "WHERE r.role_value >= 9999 ORDER BY u.chat_id",
            {},
        )
        return [int(row[0]) for row in rows if row and row[0] is not None]

    # -- Pinned progress card (migration 0009) -----------------------
    # users.pinned_progress_message_id holds the Telegram
    # message id of the progress card edited in place. Like the
    # word-of-the-day columns, a missing column (deploy ahead of
    # migration) logs and degrades to an unpinned card instead
    # of breaking /start or the morning send.

    supports_pinned_progress = True

    def get_pinned_progress_message_id(self, chat_id) -> int | None:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return None
        try:
            row = self._query_one(
                "SELECT pinned_progress_message_id FROM users "
                "WHERE chat_id = :chat_id",
                {"chat_id": cid},
            )
        except Exception as e:
            logger.warning(
                "Could not read pinned progress id (migration "
                "0009 applied?): %s", e,
            )
            return None
        if not row or row[0] is None:
            return None
        return int(row[0])

    def set_pinned_progress_message_id(self, chat_id, message_id) -> None:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return
        try:
            self.ensure_user(cid)
            self._write(
                "UPDATE users SET pinned_progress_message_id = "
                ":message_id, updated_at = SYSTIMESTAMP "
                "WHERE chat_id = :chat_id",
                {"chat_id": cid,
                 "message_id": int(message_id) if message_id else None},
            )
        except Exception as e:
            logger.warning(
                "Could not store pinned progress id (migration "
                "0009 applied?): %s", e,
            )

    # -- Audio file_id cache (migration 0012) -----------------------
    # users.audio_file_id / audio_exercise_hash / audio_caption.
    # Missing columns (deploy ahead of migration) degrade to the
    # in-process default cache instead of breaking ``audio``.

    def get_audio_cache(self, chat_id) -> dict | None:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return None
        try:
            row = self._query_one(
                "SELECT audio_file_id, audio_exercise_hash, "
                "audio_caption FROM users WHERE chat_id = :chat_id",
                {"chat_id": cid},
            )
        except Exception as e:
            logger.warning(
                "Could not read audio cache (migration 0012 "
                "applied?): %s", e,
            )
            return super().get_audio_cache(cid)
        if not row or not row[0]:
            return None
        return {
            "file_id": _text(row[0]),
            "exercise_hash": _text(row[1]),
            "caption": _text(row[2]) or None,
        }

    def set_audio_cache(self, chat_id, file_id: str,
                        exercise_hash: str,
                        caption: str | None = None) -> None:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return
        try:
            self.ensure_user(cid)
            self._write(
                "UPDATE users SET audio_file_id = :file_id, "
                "audio_exercise_hash = :exercise_hash, "
                "audio_caption = :caption, "
                "updated_at = SYSTIMESTAMP "
                "WHERE chat_id = :chat_id",
                {"chat_id": cid, "file_id": file_id,
                 "exercise_hash": exercise_hash,
                 "caption": (caption or "")[:1024] or None},
            )
        except Exception as e:
            logger.warning(
                "Could not store audio cache (migration 0012 "
                "applied?): %s", e,
            )
            super().set_audio_cache(cid, file_id, exercise_hash, caption)

    def clear_audio_cache(self, chat_id) -> None:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return
        super().clear_audio_cache(cid)
        try:
            self._write(
                "UPDATE users SET audio_file_id = NULL, "
                "audio_exercise_hash = NULL, audio_caption = NULL, "
                "updated_at = SYSTIMESTAMP "
                "WHERE chat_id = :chat_id",
                {"chat_id": cid},
            )
        except Exception as e:
            logger.warning(
                "Could not clear audio cache (migration 0012 "
                "applied?): %s", e,
            )

    def _level_for(self, cid: int) -> str:
        row = self._query_one(
            "SELECT level_code FROM users WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        return _text(row[0]).strip() if row else "A1"

    def get_user_level(self, chat_id=None) -> str:
        """``users.level_code`` for the chat (fallback A1).

        Used to frame AI prompts as preparation for that
        level's certificate exam. Unknown/empty levels read
        as A1; normalisation happens in the prompt layer.
        """
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return "A1"
        self.ensure_user(cid)
        return self._level_for(cid) or "A1"

    def set_user_level(self, chat_id, level: str) -> None:
        """Updates ``users.level_code`` for the chat.

        Caller validates ``level`` against the CEFR whitelist;
        stored uppercase so prompt framing and context lookup
        match exactly.
        """
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        self._write(
            "UPDATE users SET level_code = :level_code, "
            "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
            {"chat_id": cid, "level_code": str(level).strip().upper()},
        )

    # -- Word of the day ------------------------------------------------

    def get_last_word_of_day(self, chat_id=None) -> tuple[str, str] | None:
        """(word, YYYY-MM-DD) last sent, or None.

        Columns added by migration 0006_word_of_day; if they do
        not exist yet (deploy ahead of migration) this logs and
        returns None instead of breaking the morning task.
        """
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return None
        try:
            row = self._query_one(
                "SELECT last_word_of_day, last_word_of_day_date "
                "FROM users WHERE chat_id = :chat_id",
                {"chat_id": cid},
            )
        except Exception as e:
            logger.warning(
                "Could not read last word of the day (migration "
                "0006 applied?): %s", e,
            )
            return None
        if not row or not _text(row[0]).strip():
            return None
        value = row[1] if len(row) > 1 else None
        if isinstance(value, (datetime, date)):
            date_str = value.strftime("%Y-%m-%d")
        else:
            date_str = _text(value).strip()
        return (_text(row[0]).strip(), date_str)

    def set_last_word_of_day(self, word: str, date_str: str,
                             chat_id=None) -> None:
        """Records today's word (migration 0006 columns).

        Failure is logged, never raised: remembering the word
        must not break sending the morning exercise.
        """
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return
        try:
            self.ensure_user(cid)
            self._write(
                "UPDATE users SET last_word_of_day = :word, "
                "last_word_of_day_date = "
                "TO_DATE(:date_str, 'YYYY-MM-DD'), "
                "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
                {"chat_id": cid, "word": word[:200],
                 "date_str": date_str},
            )
        except Exception as e:
            logger.warning(
                "Could not store last word of the day (migration "
                "0006 applied?): %s", e,
            )

    def set_last_word(self, word: str, chat_id=None) -> None:
        """Records a manual ``word`` without touching the date.

        Only ``last_word_of_day`` is updated, so the morning
        already-sent check (which compares the date) is
        unaffected; the next pick excludes this word.
        Failure is logged, never raised.
        """
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return
        try:
            self.ensure_user(cid)
            self._write(
                "UPDATE users SET last_word_of_day = :word, "
                "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
                {"chat_id": cid, "word": word[:200]},
            )
        except Exception as e:
            logger.warning(
                "Could not store last word (migration "
                "0006 applied?): %s", e,
            )

    # -- Daily pre-generation -------------------------------------------
    # daily_pregenerated (migration 0007): one row per
    # (chat_id, run_date) with the word + exercise generated at
    # 04:00 for the 07:00 send. Unlike the word-of-the-day
    # columns above, these methods raise on DB errors (missing
    # table included): the pre-generation job and the morning
    # send catch per user and fall back to on-the-fly
    # generation, so deploying ahead of the migration degrades
    # to generating at 07:00 instead of breaking the send.

    supports_pregeneration = True

    def list_eligible_chat_ids(
        self, after_chat_id=None, limit: int = 50,
    ) -> list[int]:
        """Eligible users for the daily send, keyset-paginated.

        Everyone except blocked chats, ascending chat_id,
        strictly after ``after_chat_id`` (None = from the
        start). Keyset (not OFFSET) so concurrent registrations
        cannot shift the walk.
        """
        after = None
        if after_chat_id is not None and str(after_chat_id).strip() != "":
            after = int(after_chat_id)
        rows = self._query_all(
            "SELECT chat_id FROM users "
            "WHERE COALESCE(tier, 'free') <> 'blocked' "
            "AND (:after_chat_id IS NULL OR chat_id > :after_chat_id) "
            "ORDER BY chat_id FETCH FIRST :limit ROWS ONLY",
            {"after_chat_id": after,
             "limit": max(1, min(int(limit), 1000))},
        )
        return [int(row[0]) for row in rows]

    def get_pregenerated(self, chat_id, date_str: str) -> dict | None:
        """Stored row for one user/day as a dict, or None."""
        cid = self._require_chat_id(chat_id)
        row = self._query_one(
            "SELECT exercise_text, pending_context, word, "
            "word_message, status, error_message "
            "FROM daily_pregenerated "
            "WHERE chat_id = :chat_id "
            "AND run_date = TO_DATE(:date_str, 'YYYY-MM-DD')",
            {"chat_id": cid, "date_str": date_str},
        )
        if row is None:
            return None
        return {
            "chat_id": cid,
            "date": date_str,
            "exercise_text": _text(row[0]) or None,
            "pending_context": _text(row[1]) or None,
            "word": _text(row[2]).strip() or None,
            "word_message": _text(row[3]) or None,
            "status": _text(row[4]).strip().lower() or "ready",
            "error_message": _text(row[5]) or None,
        }

    def save_pregenerated(
        self, chat_id, date_str: str, exercise_text: str,
        pending_context: str | None = None,
        word: str | None = None,
        word_message: str | None = None,
    ) -> None:
        """Upserts ready content; never overwrites a sent row.

        The orchestrator skips ready/sent rows, so in practice
        this inserts a missing row or replaces a failed one;
        the ``status <> 'sent'`` guard makes a racing re-run
        harmless even if that check is bypassed.
        """
        cid = self._require_chat_id(chat_id)
        params = {
            "chat_id": cid,
            "date_str": date_str,
            "exercise_text": exercise_text,
            "pending_context": pending_context,
            "word": word[:200] if word else None,
            "word_message": word_message,
        }
        self._write(
            "MERGE INTO daily_pregenerated d "
            "USING (SELECT :chat_id AS chat_id, "
            "TO_DATE(:date_str, 'YYYY-MM-DD') AS run_date "
            "FROM dual) s "
            "ON (d.chat_id = s.chat_id AND d.run_date = s.run_date) "
            "WHEN MATCHED THEN UPDATE SET "
            "d.exercise_text = :exercise_text, "
            "d.pending_context = :pending_context, "
            "d.word = :word, "
            "d.word_message = :word_message, "
            "d.status = 'ready', "
            "d.error_message = NULL, "
            "d.generated_at = SYSTIMESTAMP, "
            "d.sent_at = NULL, "
            "d.updated_at = SYSTIMESTAMP "
            "WHERE d.status <> 'sent' "
            "WHEN NOT MATCHED THEN INSERT "
            "(chat_id, run_date, exercise_text, pending_context, "
            "word, word_message, status, error_message, "
            "generated_at, sent_at, updated_at) VALUES "
            "(:chat_id, TO_DATE(:date_str, 'YYYY-MM-DD'), "
            ":exercise_text, :pending_context, :word, "
            ":word_message, 'ready', NULL, SYSTIMESTAMP, NULL, "
            "SYSTIMESTAMP)",
            params,
        )

    def mark_pregenerated_sent(self, chat_id, date_str: str) -> None:
        """Marks the row sent (idempotent: sent_at is kept)."""
        cid = self._require_chat_id(chat_id)
        self._write(
            "UPDATE daily_pregenerated "
            "SET status = 'sent', sent_at = SYSTIMESTAMP, "
            "error_message = NULL, updated_at = SYSTIMESTAMP "
            "WHERE chat_id = :chat_id "
            "AND run_date = TO_DATE(:date_str, 'YYYY-MM-DD') "
            "AND status <> 'sent'",
            {"chat_id": cid, "date_str": date_str},
        )

    def mark_pregenerated_failed(
        self, chat_id, date_str: str, error: str | None = None,
    ) -> None:
        """Upserts a failed row; never overwrites a sent row.

        Inserts when generation failed before anything could
        be saved (exercise_text stays NULL), so the morning
        send can see the failure and retry on the fly.
        """
        cid = self._require_chat_id(chat_id)
        self._write(
            "MERGE INTO daily_pregenerated d "
            "USING (SELECT :chat_id AS chat_id, "
            "TO_DATE(:date_str, 'YYYY-MM-DD') AS run_date "
            "FROM dual) s "
            "ON (d.chat_id = s.chat_id AND d.run_date = s.run_date) "
            "WHEN MATCHED THEN UPDATE SET "
            "d.status = 'failed', "
            "d.error_message = :error_message, "
            "d.updated_at = SYSTIMESTAMP "
            "WHERE d.status <> 'sent' "
            "WHEN NOT MATCHED THEN INSERT "
            "(chat_id, run_date, status, error_message, "
            "updated_at) VALUES "
            "(:chat_id, TO_DATE(:date_str, 'YYYY-MM-DD'), "
            "'failed', :error_message, SYSTIMESTAMP)",
            {"chat_id": cid, "date_str": date_str,
             "error_message": (error or "")[:2000] or None},
        )

    # -- Always-ready next exercise (migration 0010) -------------
    # next_exercise: one row per user with the next daily
    # exercise, generated asynchronously after the user replies
    # to the current one or consumes one, replacing the 04:00
    # pre-generation job. Methods raise on DB errors; callers
    # catch per user and fall back to on-demand generation, so
    # deploying ahead of the migration degrades gracefully.

    def get_next_exercise(self, chat_id) -> dict | None:
        """Stored next exercise for one user as a dict, or None."""
        cid = self._require_chat_id(chat_id)
        row = self._query_one(
            "SELECT exercise_text, pending_context, status, "
            "error_message FROM next_exercise "
            "WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        if row is None:
            return None
        return {
            "chat_id": cid,
            "exercise_text": _text(row[0]) or None,
            "pending_context": _text(row[1]) or None,
            "status": _text(row[2]).strip().lower() or "ready",
            "error_message": _text(row[3]) or None,
        }

    def save_next_exercise(self, chat_id, exercise_text: str,
                           pending_context: str | None = None) -> None:
        """Upserts the ready next exercise for one user."""
        cid = self._require_chat_id(chat_id)
        self._write(
            "MERGE INTO next_exercise d "
            "USING (SELECT :chat_id AS chat_id FROM dual) s "
            "ON (d.chat_id = s.chat_id) "
            "WHEN MATCHED THEN UPDATE SET "
            "d.exercise_text = :exercise_text, "
            "d.pending_context = :pending_context, "
            "d.status = 'ready', d.error_message = NULL, "
            "d.generated_at = SYSTIMESTAMP, "
            "d.updated_at = SYSTIMESTAMP "
            "WHEN NOT MATCHED THEN INSERT "
            "(chat_id, exercise_text, pending_context, status, "
            "error_message, generated_at, updated_at) VALUES "
            "(:chat_id, :exercise_text, :pending_context, "
            "'ready', NULL, SYSTIMESTAMP, SYSTIMESTAMP)",
            {"chat_id": cid, "exercise_text": exercise_text,
             "pending_context": pending_context},
        )

    def clear_next_exercise(self, chat_id) -> None:
        """Deletes the stored next exercise after consumption."""
        cid = self._require_chat_id(chat_id)
        self._write(
            "DELETE FROM next_exercise WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )

    def mark_next_exercise_failed(self, chat_id,
                                  error: str | None = None) -> None:
        """Upserts a failed marker; never clobbers a ready row."""
        cid = self._require_chat_id(chat_id)
        self._write(
            "MERGE INTO next_exercise d "
            "USING (SELECT :chat_id AS chat_id FROM dual) s "
            "ON (d.chat_id = s.chat_id) "
            "WHEN MATCHED THEN UPDATE SET "
            "d.status = 'failed', "
            "d.error_message = :error_message, "
            "d.updated_at = SYSTIMESTAMP "
            "WHERE d.status <> 'ready' "
            "WHEN NOT MATCHED THEN INSERT "
            "(chat_id, status, error_message, updated_at) VALUES "
            "(:chat_id, 'failed', :error_message, SYSTIMESTAMP)",
            {"chat_id": cid,
             "error_message": (error or "")[:2000] or None},
        )


    # -- Daily send claims / sweeper (migration 0014) -------------
    # sent_daily: one row per user. Every instance runs the
    # sweeper every 30 minutes; claiming is atomic (SELECT ...
    # FOR UPDATE SKIP LOCKED in a short transaction, commit,
    # then send), so two instances never send the same user.
    # last_sent_at is anchored to the scheduled morning time
    # of the send day: a late success (retries until 10:00)
    # does not push tomorrow's eligibility past 07:00.

    supports_sent_daily = True

    def ensure_sent_daily_rows(self) -> None:
        """Backfills claim rows for users missing one."""
        self._write(
            "INSERT INTO sent_daily (chat_id) "
            "SELECT u.chat_id FROM users u WHERE NOT EXISTS "
            "(SELECT 1 FROM sent_daily sd "
            "WHERE sd.chat_id = u.chat_id)",
            {},
        )

    def claim_sent_daily(self, *, exclude_chat_ids=(), now,
                         claimed_by: str = "") -> dict | None:
        """Claims one eligible row; {chat_id, failed_count}.

        Eligible: tier not blocked, status null or stale
        processing (lease 15 min), last_sent_at null or
        >23h old, failed_count < 30, not attempted this run.
        Timestamps are naive Europe/Zurich wall time, matching
        the anchored last_sent_at the bot writes.
        """
        naive_now = now.replace(tzinfo=None)
        params = {
            "cutoff": naive_now - timedelta(hours=23),
            "lease_cutoff": naive_now - timedelta(minutes=15),
        }
        exclude_sql = ""
        excluded = [int(c) for c in exclude_chat_ids]
        if excluded:
            placeholders = []
            for i, cid in enumerate(excluded):
                key = f"excl_{i}"
                placeholders.append(f":{key}")
                params[key] = cid
            exclude_sql = (
                "AND sd.chat_id NOT IN ("
                + ", ".join(placeholders) + ") "
            )
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT sd.chat_id, sd.failed_count "
                    "FROM sent_daily sd "
                    "JOIN users u ON u.chat_id = sd.chat_id "
                    "WHERE COALESCE(u.tier, 'free') <> 'blocked' "
                    "AND (sd.status IS NULL OR "
                    "(sd.status = 'processing' AND "
                    "(sd.claimed_at IS NULL OR "
                    "sd.claimed_at < :lease_cutoff))) "
                    "AND (sd.last_sent_at IS NULL OR "
                    "sd.last_sent_at < :cutoff) "
                    "AND sd.failed_count < 30 "
                    + exclude_sql +
                    "ORDER BY sd.chat_id "
                    "FETCH FIRST 1 ROW ONLY "
                    "FOR UPDATE OF sd.chat_id SKIP LOCKED",
                    params,
                )
                row = cur.fetchone()
                if row is None:
                    conn.rollback()
                    return None
                chat_id, failed_count = int(row[0]), int(row[1] or 0)
                cur.execute(
                    "UPDATE sent_daily SET status = 'processing', "
                    "claimed_at = :claimed_at, "
                    "claimed_by = :claimed_by "
                    "WHERE chat_id = :chat_id",
                    {"chat_id": chat_id,
                     "claimed_at": naive_now,
                     "claimed_by": (claimed_by or "")[:64] or None},
                )
                conn.commit()
                return {"chat_id": chat_id,
                        "failed_count": failed_count}
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
        finally:
            pool.release(conn)

    def mark_sent_daily_success(self, chat_id, anchor) -> None:
        cid = self._require_chat_id(chat_id)
        self._write(
            "UPDATE sent_daily SET status = NULL, "
            "claimed_at = NULL, claimed_by = NULL, "
            "failed_count = 0, last_sent_at = :anchor "
            "WHERE chat_id = :chat_id",
            {"chat_id": cid,
             "anchor": anchor.replace(tzinfo=None)},
        )

    def mark_sent_daily_failed(self, chat_id, *,
                               park: bool = False) -> None:
        cid = self._require_chat_id(chat_id)
        self._write(
            "UPDATE sent_daily SET status = NULL, "
            "claimed_at = NULL, claimed_by = NULL, "
            "failed_count = CASE WHEN :park = 1 THEN 30 "
            "ELSE failed_count + 1 END "
            "WHERE chat_id = :chat_id",
            {"chat_id": cid, "park": 1 if park else 0},
        )

    # -- Webhook dedupe (migration 0015) -------------------------
    # processed_updates: PK insert before processing. A retry
    # landing on another instance hits ORA-00001 and is dropped.
    # Other DB errors raise; the webhook guard falls back to
    # in-memory dedupe and logs critically.

    supports_processed_updates = True

    def record_update_if_new(self, update_id: int) -> bool:
        try:
            self._write(
                "INSERT INTO processed_updates (update_id) "
                "VALUES (:update_id)",
                {"update_id": int(update_id)},
            )
        except Exception as exc:
            if _is_unique_violation(exc):
                return False
            raise
        return True

    def cleanup_processed_updates(self, days: int = 7) -> int:
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                cur.execute(
                    "DELETE FROM processed_updates "
                    "WHERE received_at < SYSTIMESTAMP "
                    "- NUMTODSINTERVAL(:days, 'DAY')",
                    {"days": int(days)},
                )
                deleted = getattr(cur, "rowcount", 0) or 0
                conn.commit()
                return deleted
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
        finally:
            pool.release(conn)

    # -- Shared word queue (migration 0025) -----------------------
    # About 100 pre-generated words consumed by all customers via
    # one monotonic served counter in word_queue_state (never
    # reset). Refill appends the next batch when 20 or fewer
    # remain; consumed rows are pruned keeping the last 100 as an
    # emergency reservoir. Methods raise on DB errors; callers
    # catch and fall back, so deploying ahead of migration 0025
    # degrades to single-word generation instead of silence.
    # next_text (migration 0011) follows below.

    supports_word_queue = True
    supports_next_text = True

    def get_level_contexts(self) -> dict[str, str]:
        """Raw ``context_levels`` word lists by level.

        Deliberately no built-in fallback here: placeholder
        C1/C2 rows must be skipped by the queue builder, not
        silently replaced with a lower-level default list.
        """
        rows = self._query_all(
            "SELECT level_code, context_text FROM context_levels",
            {},
        )
        return {
            _text(r[0]).strip().upper(): _text(r[1])
            for r in rows
            if _text(r[0]).strip()
        }

    def get_word_queue_status(self) -> dict:
        row = self._query_one(
            "SELECT s.served_counter, "
            "(SELECT NVL(MAX(id), 0) FROM word_queue), "
            "(SELECT COUNT(*) FROM word_queue) "
            "FROM word_queue_state s WHERE s.id = 1",
            {},
        )
        if row is None:
            return {"counter": 0, "max_id": 0, "remaining": 0,
                    "total": 0}
        counter, max_id, total = (int(row[0]), int(row[1]),
                                  int(row[2]))
        return {"counter": counter, "max_id": max_id,
                "remaining": max(0, max_id - counter),
                "total": total}

    def get_word_queue_words(self) -> list[str]:
        rows = self._query_all(
            "SELECT word FROM word_queue ORDER BY id", {})
        return [_text(r[0]).strip() for r in rows if _text(r[0])]

    def claim_word_queue_refill(self, claimed_by: str = "") -> bool:
        """Atomic refill lease on the single state row.

        The UPDATE matches only when no claim exists or the
        claim is older than 10 minutes (owner crashed or its
        generation failed). First claimant refreshes
        refill_claimed_at, so a second claimant's UPDATE no
        longer matches. Age condition alone decides: binding a
        read-back timestamp never compares equal in Oracle
        (verified live 2026-12-21, PR #83).
        """
        taken = self._write(
            "UPDATE word_queue_state "
            "SET refill_claimed_at = SYSTIMESTAMP, "
            "refill_claimed_by = :claimed_by "
            "WHERE id = 1 AND (refill_claimed_at IS NULL "
            "OR refill_claimed_at < SYSTIMESTAMP "
            "- NUMTODSINTERVAL(10, 'MINUTE'))",
            {"claimed_by": (claimed_by or "")[:64] or None},
        )
        return taken == 1

    def append_word_queue(self, entries: list[dict]) -> None:
        for entry in entries:
            self._write(
                "INSERT INTO word_queue "
                "(level_code, word, message) "
                "VALUES (:level_code, :word, :message)",
                {"level_code": entry.get("level"),
                 "word": str(entry["word"])[:200],
                 "message": entry["message"]},
            )

    def prune_word_queue(self, keep_behind: int = 100) -> int:
        """Deletes consumed rows beyond the reservoir window.

        Keeps the last ``keep_behind`` served rows so an
        exhausted queue can degrade to repeats from DB while
        refill retries. Rows ahead of the counter are never
        touched.
        """
        return self._write(
            "DELETE FROM word_queue WHERE id <= "
            "(SELECT served_counter FROM word_queue_state "
            "WHERE id = 1) - :keep_behind",
            {"keep_behind": int(keep_behind)},
        )

    def take_next_queue_word(self) -> dict | None:
        """Atomically advances the global counter by one.

        The UPDATE only matches while the counter is behind
        the last generated row, so the counter never advances
        past the end of the queue; exhausted returns None and
        the caller serves from the reservoir instead. Two
        customers can only receive the same fresh word if a
        row was pruned between increment and read, which the
        100-row reservoir window makes practically impossible;
        duplicates are acceptable by design anyway.
        """
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                out = cur.var(int)
                cur.execute(
                    "UPDATE word_queue_state "
                    "SET served_counter = served_counter + 1 "
                    "WHERE id = 1 AND served_counter < "
                    "(SELECT NVL(MAX(id), 0) FROM word_queue) "
                    "RETURNING served_counter INTO :counter",
                    {"counter": out},
                )
                if not cur.rowcount:
                    conn.rollback()
                    return None
                value = out.getvalue()
                counter = int(
                    value[0] if isinstance(value, list) else value)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
        finally:
            pool.release(conn)
        row = self._query_one(
            "SELECT id, word, message FROM word_queue "
            "WHERE id = :counter",
            {"counter": counter},
        )
        if row is None:
            return None
        status = self.get_word_queue_status()
        return {"id": int(row[0]), "word": _text(row[1]).strip(),
                "message": _text(row[2]),
                "remaining": status["remaining"]}

    def take_reservoir_queue_word(self) -> dict | None:
        row = self._query_one(
            "SELECT id, word, message FROM word_queue "
            "ORDER BY DBMS_RANDOM.VALUE FETCH FIRST 1 ROW ONLY",
            {},
        )
        if row is None:
            return None
        return {"id": int(row[0]), "word": _text(row[1]).strip(),
                "message": _text(row[2]), "remaining": 0}

    def get_next_text(self, chat_id) -> dict | None:
        cid = self._require_chat_id(chat_id)
        row = self._query_one(
            "SELECT text_content, status, error_message "
            "FROM next_text WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        if row is None:
            return None
        return {
            "chat_id": cid,
            "text": _text(row[0]) or None,
            "status": _text(row[1]).strip().lower() or "ready",
            "error_message": _text(row[2]) or None,
        }

    def save_next_text(self, chat_id, text: str) -> None:
        cid = self._require_chat_id(chat_id)
        self._write(
            "MERGE INTO next_text d "
            "USING (SELECT :chat_id AS chat_id FROM dual) s "
            "ON (d.chat_id = s.chat_id) "
            "WHEN MATCHED THEN UPDATE SET "
            "d.text_content = :text_content, "
            "d.status = 'ready', d.error_message = NULL, "
            "d.generated_at = SYSTIMESTAMP, "
            "d.updated_at = SYSTIMESTAMP "
            "WHEN NOT MATCHED THEN INSERT "
            "(chat_id, text_content, status, error_message, "
            "generated_at, updated_at) VALUES "
            "(:chat_id, :text_content, 'ready', NULL, "
            "SYSTIMESTAMP, SYSTIMESTAMP)",
            {"chat_id": cid, "text_content": text},
        )

    def clear_next_text(self, chat_id) -> None:
        cid = self._require_chat_id(chat_id)
        self._write(
            "DELETE FROM next_text WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )

    def mark_next_text_failed(self, chat_id,
                              error: str | None = None) -> None:
        cid = self._require_chat_id(chat_id)
        self._write(
            "MERGE INTO next_text d "
            "USING (SELECT :chat_id AS chat_id FROM dual) s "
            "ON (d.chat_id = s.chat_id) "
            "WHEN MATCHED THEN UPDATE SET "
            "d.status = 'failed', "
            "d.error_message = :error_message, "
            "d.updated_at = SYSTIMESTAMP "
            "WHERE d.status <> 'ready' "
            "WHEN NOT MATCHED THEN INSERT "
            "(chat_id, status, error_message, updated_at) VALUES "
            "(:chat_id, 'failed', :error_message, SYSTIMESTAMP)",
            {"chat_id": cid,
             "error_message": (error or "")[:2000] or None},
        )

    # -- Flashcard sessions (migration 0013) ----------------------
    # Structured card sets as JSON, one row per session; the
    # buttons carry only the session id. Methods raise on DB
    # errors; callers catch and fall back to the in-process
    # cache, so deploying ahead of the migration still works.

    supports_flashcard_sessions = True

    def save_flashcard_session(self, chat_id, session_id: str,
                               cards: list[dict]) -> str | None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        self._write(
            "INSERT INTO flashcard_sessions "
            "(session_id, chat_id, cards_json, created_at, "
            "updated_at) VALUES (:session_id, :chat_id, "
            ":cards_json, SYSTIMESTAMP, SYSTIMESTAMP)",
            {"session_id": session_id, "chat_id": cid,
             "cards_json": json.dumps(cards, ensure_ascii=False)},
        )
        # Housekeeping: drop this user's sessions older than
        # 7 days so the table cannot grow without bound.
        self._write(
            "DELETE FROM flashcard_sessions "
            "WHERE chat_id = :chat_id "
            "AND created_at < SYSTIMESTAMP - 7",
            {"chat_id": cid},
        )
        return session_id

    def get_flashcard_session(self, chat_id,
                              session_id: str) -> list[dict] | None:
        """Cards only when the session belongs to ``chat_id``."""
        cid = self._require_chat_id(chat_id)
        row = self._query_one(
            "SELECT cards_json FROM flashcard_sessions "
            "WHERE session_id = :session_id "
            "AND chat_id = :chat_id",
            {"session_id": session_id, "chat_id": cid},
        )
        if row is None:
            return None
        try:
            cards = _json_value(row[0])
        except (ValueError, TypeError):
            logger.warning(
                "Corrupt cards_json for flashcard session %s",
                session_id,
            )
            return None
        return cards if isinstance(cards, list) and cards else None


    # -- Lessons (migration 0017) -----------------------------------
    # Chapters/exercises content is DB-stored (seed loader writes
    # it as ADMIN); the bot writes sessions/progress. Missing
    # tables (deploy ahead of 0017) raise LessonsUnavailableError
    # so the handler shows a visible Italian message.

    supports_lessons = True

    def _lesson_guard(self, fn):
        try:
            return fn()
        except Exception as e:
            if _is_missing_table(e):
                raise LessonsUnavailableError(
                    "lesson tables missing (migration 0017)"
                ) from e
            raise

    def list_lesson_chapters(self, chat_id, level: str) -> list[dict]:
        cid = self._require_chat_id(chat_id)
        rows = self._lesson_guard(lambda: self._query_all(
            "SELECT c.chapter_id, c.slug, c.position, c.title_it, "
            "p.completed_at, "
            "(SELECT COUNT(*) FROM lesson_exercises e "
            " WHERE e.chapter_id = c.chapter_id "
            " AND e.is_published = 1) "
            "FROM lesson_chapters c "
            "LEFT JOIN user_chapter_progress p "
            "ON p.chapter_id = c.chapter_id AND p.chat_id = :chat_id "
            "WHERE c.level_code = :level_code AND c.is_published = 1 "
            "ORDER BY c.position, c.slug",
            {"chat_id": cid, "level_code": str(level).upper()},
        ))
        return [{
            "chapter_id": int(r[0]), "slug": _text(r[1]),
            "position": int(r[2]), "title_it": _text(r[3]),
            "completed": r[4] is not None,
            "exercise_count": int(r[5] or 0),
        } for r in rows]

    def get_lesson_chapter(self, chapter_id) -> dict | None:
        row = self._lesson_guard(lambda: self._query_one(
            "SELECT chapter_id, level_code, slug, position, "
            "title_it, content, content_version, "
            "(SELECT COUNT(*) FROM lesson_exercises e "
            " WHERE e.chapter_id = lesson_chapters.chapter_id "
            " AND e.is_published = 1) "
            "FROM lesson_chapters "
            "WHERE chapter_id = :chapter_id AND is_published = 1",
            {"chapter_id": int(chapter_id)},
        ))
        if row is None:
            return None
        return {
            "chapter_id": int(row[0]), "level_code": _text(row[1]),
            "slug": _text(row[2]), "position": int(row[3]),
            "title_it": _text(row[4]), "content": _text(row[5]),
            "content_version": int(row[6] or 1),
            "exercise_count": int(row[7] or 0),
        }

    def list_lesson_exercises(self, chapter_id) -> list[dict]:
        rows = self._lesson_guard(lambda: self._query_all(
            "SELECT exercise_id, slug, position, exercise_type, "
            "prompt, payload, explanation_it "
            "FROM lesson_exercises "
            "WHERE chapter_id = :chapter_id AND is_published = 1 "
            "ORDER BY position, slug",
            {"chapter_id": int(chapter_id)},
        ))
        return [{
            "exercise_id": int(r[0]), "slug": _text(r[1]),
            "position": int(r[2]), "exercise_type": _text(r[3]),
            "prompt": _text(r[4]), "payload": _payload_value(r[5]),
            "explanation_it": _text(r[6]),
        } for r in rows]

    def _lesson_transaction(self, work):
        pool = self._get_pool()
        conn = pool.acquire()
        try:
            cur = conn.cursor()
            try:
                result = work(cur)
                conn.commit()
                return result
            except Exception as e:
                conn.rollback()
                if _is_missing_table(e):
                    raise LessonsUnavailableError(
                        "lesson tables missing (migration 0017)"
                    ) from e
                raise
            finally:
                cur.close()
        finally:
            pool.release(conn)

    def start_lesson_session(self, chat_id, chapter_id,
                             exercise_ids: list[int]) -> int:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)

        def work(cur):
            cur.execute(
                "UPDATE lesson_attempt_sessions "
                "SET state = 'abandoned' "
                "WHERE chat_id = :chat_id AND state = 'active'",
                {"chat_id": cid},
            )
            cur.execute(
                "DELETE FROM lesson_attempt_sessions "
                "WHERE state IN ('finished','abandoned','expired') "
                "AND expires_at < SYSTIMESTAMP",
            )
            out = cur.var(int)
            cur.execute(
                "INSERT INTO lesson_attempt_sessions "
                "(chat_id, chapter_id, state, exercise_ids, "
                "current_idx, correct_count) VALUES "
                "(:chat_id, :chapter_id, 'active', :exercise_ids, "
                "0, 0) RETURNING session_id INTO :session_id",
                {"chat_id": cid, "chapter_id": int(chapter_id),
                 "exercise_ids": json.dumps(
                     [int(i) for i in exercise_ids]),
                 "session_id": out},
            )
            value = out.getvalue()
            return int(value[0] if isinstance(value, list) else value)

        return self._lesson_transaction(work)

    @staticmethod
    def _session_row(row) -> dict | None:
        if row is None:
            return None
        try:
            ids = _json_value(row[4])
        except (ValueError, TypeError):
            ids = []
        return {
            "session_id": int(row[0]), "chat_id": int(row[1]),
            "chapter_id": int(row[2]), "state": _text(row[3]),
            "exercise_ids": [int(i) for i in ids] if isinstance(
                ids, list) else [],
            "current_idx": int(row[5] or 0),
            "correct_count": int(row[6] or 0),
            "partial_answer": _text(row[7]) or None,
        }

    _SESSION_COLS = (
        "session_id, chat_id, chapter_id, state, exercise_ids, "
        "current_idx, correct_count, partial_answer"
    )

    def get_lesson_session(self, chat_id, session_id) -> dict | None:
        cid = self._require_chat_id(chat_id)
        row = self._lesson_guard(lambda: self._query_one(
            f"SELECT {self._SESSION_COLS} "
            "FROM lesson_attempt_sessions "
            "WHERE session_id = :session_id AND chat_id = :chat_id",
            {"session_id": int(session_id), "chat_id": cid},
        ))
        return self._session_row(row)

    def get_active_lesson_session(self, chat_id) -> dict | None:
        cid = self._require_chat_id(chat_id)
        row = self._lesson_guard(lambda: self._query_one(
            f"SELECT {self._SESSION_COLS} "
            "FROM lesson_attempt_sessions "
            "WHERE chat_id = :chat_id AND state = 'active' "
            "AND expires_at > SYSTIMESTAMP",
            {"chat_id": cid},
        ))
        return self._session_row(row)

    def set_lesson_partial(self, session_id, expected_idx: int,
                           partial: str | None) -> bool:
        rowcount = self._lesson_guard(lambda: self._write(
            "UPDATE lesson_attempt_sessions "
            "SET partial_answer = :partial "
            "WHERE session_id = :session_id AND state = 'active' "
            "AND current_idx = :expected_idx",
            {"session_id": int(session_id), "partial": partial,
             "expected_idx": int(expected_idx)},
        ))
        return rowcount > 0

    def advance_lesson_session(self, session_id, expected_idx: int,
                               correct_delta: int) -> bool:
        rowcount = self._lesson_guard(lambda: self._write(
            "UPDATE lesson_attempt_sessions "
            "SET current_idx = current_idx + 1, "
            "correct_count = correct_count + :delta, "
            "partial_answer = NULL "
            "WHERE session_id = :session_id AND state = 'active' "
            "AND current_idx = :expected_idx",
            {"session_id": int(session_id),
             "delta": int(correct_delta),
             "expected_idx": int(expected_idx)},
        ))
        return rowcount > 0

    def finish_lesson_session(self, chat_id, session_id) -> dict | None:
        cid = self._require_chat_id(chat_id)

        def work(cur):
            cur.execute(
                f"SELECT {self._SESSION_COLS} "
                "FROM lesson_attempt_sessions "
                "WHERE session_id = :session_id "
                "AND chat_id = :chat_id AND state = 'active' "
                "FOR UPDATE",
                {"session_id": int(session_id), "chat_id": cid},
            )
            session = self._session_row(cur.fetchone())
            if session is None:
                return None
            total = len(session["exercise_ids"])
            if session["current_idx"] < total:
                return None
            correct = session["correct_count"]
            completed = total > 0 and correct == total
            cur.execute(
                "UPDATE lesson_attempt_sessions "
                "SET state = 'finished' WHERE session_id = :session_id",
                {"session_id": int(session_id)},
            )
            cur.execute(
                "SELECT content_version FROM lesson_chapters "
                "WHERE chapter_id = :chapter_id",
                {"chapter_id": session["chapter_id"]},
            )
            row = cur.fetchone()
            version = int(row[0]) if row else 1
            cur.execute(
                "MERGE INTO user_chapter_progress p USING "
                "(SELECT :chat_id AS chat_id, "
                ":chapter_id AS chapter_id FROM dual) s "
                "ON (p.chat_id = s.chat_id "
                "AND p.chapter_id = s.chapter_id) "
                "WHEN MATCHED THEN UPDATE SET "
                "p.attempts = p.attempts + 1, "
                "p.best_correct = GREATEST(p.best_correct, :correct), "
                "p.best_total = CASE WHEN :correct >= p.best_correct "
                "THEN :total ELSE p.best_total END, "
                "p.completed_at = COALESCE(p.completed_at, "
                "CASE WHEN :completed = 1 THEN SYSTIMESTAMP END), "
                "p.completed_version = COALESCE(p.completed_version, "
                "CASE WHEN :completed = 1 THEN :version END), "
                "p.last_attempt_at = SYSTIMESTAMP "
                "WHEN NOT MATCHED THEN INSERT "
                "(chat_id, chapter_id, completed_at, "
                "completed_version, attempts, best_correct, "
                "best_total, last_attempt_at) VALUES "
                "(:chat_id, :chapter_id, "
                "CASE WHEN :completed = 1 THEN SYSTIMESTAMP END, "
                "CASE WHEN :completed = 1 THEN :version END, "
                "1, :correct, :total, SYSTIMESTAMP)",
                {"chat_id": cid,
                 "chapter_id": session["chapter_id"],
                 "correct": correct, "total": total,
                 "completed": 1 if completed else 0,
                 "version": version},
            )
            cur.execute(
                "SELECT attempts, completed_at "
                "FROM user_chapter_progress "
                "WHERE chat_id = :chat_id "
                "AND chapter_id = :chapter_id",
                {"chat_id": cid,
                 "chapter_id": session["chapter_id"]},
            )
            row = cur.fetchone()
            return {
                "correct": correct, "total": total,
                "completed": bool(row and row[1] is not None),
                "attempts": int(row[0]) if row else 1,
            }

        return self._lesson_transaction(work)

    def abandon_lesson_sessions(self, chat_id) -> None:
        cid = self._require_chat_id(chat_id)
        try:
            self._write(
                "UPDATE lesson_attempt_sessions "
                "SET state = 'abandoned' "
                "WHERE chat_id = :chat_id AND state = 'active'",
                {"chat_id": cid},
            )
        except Exception as e:
            if not _is_missing_table(e):
                raise

    # -- Lesson media file_id cache (migration 0026) --------------
    # lesson_media rows keyed (level_code, slug, kind). Missing
    # table (deploy ahead of 0026) reads as a cache miss and
    # writes are dropped with a warning, so the media buttons
    # degrade to "non ancora disponibile" instead of breaking
    # lessons. Concurrent first sends: last upsert wins, both
    # file_ids are valid Telegram copies of the same object.

    def get_lesson_media(self, level_code, slug, kind):
        try:
            row = self._query_one(
                "SELECT object_key, telegram_file_id "
                "FROM lesson_media "
                "WHERE level_code = :level_code "
                "AND slug = :slug AND kind = :kind",
                {"level_code": str(level_code).upper(),
                 "slug": slug, "kind": kind},
            )
        except Exception as e:
            if _is_missing_table(e):
                logger.warning(
                    "lesson_media missing (migration 0026 "
                    "applied?): %s", e)
                return None
            raise
        if row is None:
            return None
        return {
            "object_key": _text(row[0]),
            # Oracle '' is NULL: an empty id reads back None.
            "telegram_file_id": _text(row[1]) or None,
        }

    def set_lesson_media_file_id(self, level_code, slug, kind,
                                 object_key, file_id) -> None:
        try:
            self._write(
                "MERGE INTO lesson_media m USING ("
                "SELECT :level_code AS level_code, :slug AS slug, "
                ":kind AS kind FROM dual) s "
                "ON (m.level_code = s.level_code "
                "AND m.slug = s.slug AND m.kind = s.kind) "
                "WHEN MATCHED THEN UPDATE SET "
                "m.object_key = :object_key, "
                "m.telegram_file_id = :file_id, "
                "m.updated_at = SYSTIMESTAMP "
                "WHEN NOT MATCHED THEN INSERT (level_code, slug, "
                "kind, object_key, telegram_file_id) VALUES "
                "(:level_code, :slug, :kind, :object_key, "
                ":file_id)",
                {"level_code": str(level_code).upper(),
                 "slug": slug, "kind": kind,
                 "object_key": object_key, "file_id": file_id},
            )
        except Exception as e:
            if _is_missing_table(e):
                logger.warning(
                    "lesson_media missing (migration 0026 "
                    "applied?); file_id not cached: %s", e)
                return
            raise

    # -- Personal-words wizard (migration 0018) --------------------
    # One wizard state row per chat (PK chat_id), JSON payload,
    # 30-minute expiry refreshed on every step (expired rows
    # read back flagged, so the handler can say so once). DB-backed so a
    # step started on one instance continues on the other.
    # Missing table (deploy ahead of 0018) raises
    # PersonalWordsUnavailableError: /parola shows a visible
    # Italian message and typed input is never intercepted.

    supports_personal_words = True

    def _wizard_guard(self, fn):
        try:
            return fn()
        except Exception as e:
            if _is_missing_table(e):
                raise PersonalWordsUnavailableError(
                    "personal_word_wizard table missing "
                    "(migration 0018)"
                ) from e
            raise

    def get_personal_context(self, chat_id) -> str:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        row = self._query_one(
            "SELECT personal_context FROM users "
            "WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        return _text(row[0]) if row else ""

    def set_personal_context(self, chat_id, text: str) -> None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        self._write(
            "UPDATE users SET personal_context = :personal_context, "
            "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
            {"personal_context": text, "chat_id": cid},
        )

    def get_personal_word_wizard(self, chat_id) -> dict | None:
        cid = self._require_chat_id(chat_id)
        row = self._wizard_guard(lambda: self._query_one(
            "SELECT step, payload, "
            "CASE WHEN expires_at > SYSTIMESTAMP THEN 1 ELSE 0 END "
            "FROM personal_word_wizard "
            "WHERE chat_id = :chat_id",
            {"chat_id": cid},
        ))
        if row is None:
            return None
        try:
            data = _json_value(row[1])
        except (ValueError, TypeError):
            logger.warning(
                "Corrupt wizard payload for chat %s", cid)
            return None
        if not isinstance(data, dict):
            return None
        return {"step": _text(row[0]), "data": data,
                "expired": not (len(row) > 2 and row[2])}

    def set_personal_word_wizard(self, chat_id, step: str,
                                 data: dict) -> None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        self._wizard_guard(lambda: self._write(
            "MERGE INTO personal_word_wizard w "
            "USING (SELECT :chat_id AS chat_id FROM dual) s "
            "ON (w.chat_id = s.chat_id) "
            "WHEN MATCHED THEN UPDATE SET step = :step, "
            "payload = :payload, updated_at = SYSTIMESTAMP, "
            "expires_at = SYSTIMESTAMP + INTERVAL '30' MINUTE "
            "WHEN NOT MATCHED THEN INSERT "
            "(chat_id, step, payload, updated_at, expires_at) "
            "VALUES (:chat_id, :step, :payload, SYSTIMESTAMP, "
            "SYSTIMESTAMP + INTERVAL '30' MINUTE)",
            {"chat_id": cid, "step": step,
             "payload": json.dumps(data, ensure_ascii=False)},
        ))

    def clear_personal_word_wizard(self, chat_id) -> bool:
        cid = self._require_chat_id(chat_id)
        rowcount = self._wizard_guard(lambda: self._write(
            "DELETE FROM personal_word_wizard "
            "WHERE chat_id = :chat_id",
            {"chat_id": cid},
        ))
        return rowcount > 0

    # -- Context --------------------------------------------------------

    def _common_context(self, level: str) -> str:
        """Effective common word list for ``level``.

        The stored ``context_levels.context_text``, or the
        built-in default when the stored list is
        empty/placeholder/missing: never empty, so a missing
        DB seed can never silence the bot (2026-12-14 incident:
        an empty context made run_morning_task skip sending
        the exercise silently).
        """
        row = self._query_one(
            "SELECT context_text FROM context_levels "
            "WHERE level_code = :level_code",
            {"level_code": level},
        )
        common = _text(row[0]).strip() if row else ""
        if not common or common.startswith(_PLACEHOLDER_PREFIX):
            logger.warning(
                "Common word list for level %s is %s in "
                "context_levels; using built-in default word "
                "list. Seed context_levels to restore the full "
                "curriculum.",
                level,
                "a placeholder" if common else "empty/missing",
            )
            common = default_level_context(level)
        return common

    def get_common_context(self, chat_id) -> str:
        """Common level list only, for the /parola duplicate
        check (personal blob not merged in)."""
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        return self._common_context(self.get_user_level(cid))

    def _merged_context(self, cid: int) -> str:
        """Common level word list + full personal word-list blob.

        Both are single strings (no row per word): the common
        list from ``context_levels.context_text`` for the user's
        level, and ``users.personal_context`` appended in full
        (no cap) under "Parole personali:" when non-empty.
        """
        row = self._query_one(
            "SELECT level_code, personal_context FROM users "
            "WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        level = _text(row[0]).strip() if row else "A1"
        personal = _text(row[1]).strip() if row and len(row) > 1 else ""
        common = self._common_context(level)
        if personal:
            return common + "\n\nParole personali:\n" + personal
        return common

    def get_context(self, chat_id=None) -> str:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return ""
        self.ensure_user(cid)
        return self._merged_context(cid)

    def read_full_context(self, chat_id=None) -> str:
        return self.get_context(chat_id)

    def update_context(self, text: str, chat_id=None) -> None:
        """Appends ``text`` to the user's personal word-list blob.

        Extends ``users.personal_context`` (a single string),
        never the common level word list.
        """
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        row = self._query_one(
            "SELECT personal_context FROM users "
            "WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        existing = _text(row[0]).strip() if row else ""
        merged = (existing + "\n" + text).strip() if existing else text
        self._write(
            "UPDATE users SET personal_context = :personal_context, "
            "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
            {"personal_context": merged, "chat_id": cid},
        )

    def replace_context(self, text: str, chat_id=None) -> None:
        """Replaces the user's personal word-list blob with ``text``.

        The common level word list in ``context_levels`` is
        operator-managed and is not touched here.
        """
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        self._write(
            "UPDATE users SET personal_context = :personal_context, "
            "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
            {"personal_context": text, "chat_id": cid},
        )

    # -- Exercise ---------------------------------------------------------

    def get_exercise(self, chat_id=None) -> str:
        cid = self._resolve_chat_id(chat_id)
        if cid is None:
            return ""
        self.ensure_user(cid)
        row = self._query_one(
            "SELECT ue.custom_content, e.content, ue.answered_at "
            "FROM user_exercises ue "
            "LEFT JOIN exercises e ON e.exercise_id = ue.exercise_id "
            "WHERE ue.chat_id = :chat_id "
            "ORDER BY ue.sent_at DESC, ue.user_exercise_id DESC "
            "FETCH FIRST 1 ROWS ONLY",
            {"chat_id": cid},
        )
        if row is not None:
            # Latest row wins. An answered/discarded latest
            # row means no current exercise: never resurrect
            # an older one.
            if len(row) > 2 and row[2] is not None:
                return ""
            return _text(row[0]).strip() or _text(row[1]).strip()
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
        # New current exercise: cached audio belongs to the old
        # one. Hash mismatch would already miss, clearing keeps
        # the row honest.
        self.clear_audio_cache(cid)

    def clear_current_exercise(self, chat_id=None) -> None:
        """Mark latest exercise answered/discarded.

        Oracle treats '' as NULL, so the base class empty-row
        marker violates ck_ue_content (exercise_id/custom_
        content both NULL) and every clear failed silently.
        answered_at is the valid marker; get_exercise returns
        "" when the latest row carries it.
        """
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        self._write(
            "UPDATE user_exercises SET answered_at = SYSTIMESTAMP "
            "WHERE user_exercise_id = ("
            "SELECT MAX(user_exercise_id) FROM user_exercises "
            "WHERE chat_id = :chat_id) "
            "AND answered_at IS NULL",
            {"chat_id": cid},
        )
        # Legacy pointer must not resurrect an exercise when
        # no user_exercises row exists.
        self._write(
            "UPDATE users SET current_exercise_id = NULL, "
            "updated_at = SYSTIMESTAMP WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        self.clear_audio_cache(cid)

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

    def get_user_status(self, chat_id) -> str:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        row = self._query_one(
            "SELECT status FROM users WHERE chat_id = :chat_id",
            {"chat_id": cid},
        )
        status = _text(row[0]).strip().upper() if row else ""
        return status if status in MODE_STATUSES else ""

    def get_conversation_status(self, chat_id) -> str:
        status = self.get_user_status(chat_id)
        return CONVERSATION_STATUS if status == CONVERSATION_STATUS else ""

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
        self.set_user_status(chat_id, status)

    def set_user_status(self, chat_id, status: str) -> None:
        cid = self._require_chat_id(chat_id)
        self.ensure_user(cid)
        db_status = (
            status.lower() if status in MODE_STATUSES else "idle"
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
