# deutsch
Learning German — currently working towards A2 level, on the way to fluency.

A Telegram-style bot for practising German, built in Python.

Landing page: https://144-24-237-80.sslip.io/

## Structure
- `bot.py` — entry point
- `config.py` / `state.py` — configuration and session state
- `handlers/` — conversation handlers
- `prompts/` — prompts used for practice exercises
- `services/` — supporting services
- `tests/` — tests

## Run locally
```
pip install -r requirements.txt
python bot.py
```

## Storage

All storage goes through an interface, `StorageService`
(`services/storage.py`), which covers the learning context, the
current daily exercise, streak, conversation status/history and
user registration. Callers (bot and handlers) only use that
interface, passing the sender's `chat_id`.

The default implementation is the multi-user Oracle Autonomous
Database (`services/oracle_storage.py`: `OracleStorage`):
one `users` row per `chat_id` (status, tier free/paying/blocked,
level, streak, personal word list), one common word list per
CEFR level (`context_levels`), per-user conversation
sessions/messages, and shared daily exercises per level.
Sending `/start` registers a new `chat_id` as a `free` user
(idempotent: existing tier/status are preserved); a first
message of any other kind auto-registers defensively.

#### Learning context model (word lists only)

The context is only lists of words, each stored as a **single
string** — there is no row per word:

- **Common word list per level**: `context_levels.context_text`
  holds one word-list string for each of A1/A2/B1, shared by
  every user at that level.
- **Personal word list**: `users.personal_context` (CLOB) holds
  one word-list string per user (empty/`NULL` for a new user).
  It is merged in full at prompt time — no cap — appended after
  the common list under `Parole personali:`. The daily/`ancora`
  exercise, conversation mode, `text`, `flashcards` and the
  `context` command all use this same merged string.
- If the common list for a level is empty, missing, or still a
  `TBD:` placeholder, the bot logs a warning and falls back to
  a short built-in default word list for that level, so
  `get_context` never returns empty and `ancora` never fails
  silently. The Friday summary update appends to the user's
  personal blob, never to the shared level list.
- The legacy `user_words` table (one row per word) is
  **deprecated**: it is retained in the schema for a possible
  future per-word mastery feature, but the code neither reads
  nor writes it.

To edit a context, replace the single string, e.g. in SQL:
`UPDATE context_levels SET context_text = '<word list>' WHERE
level_code = 'A2'` for the common list, or
`UPDATE users SET personal_context = '<word list>' WHERE
chat_id = <id>` for one user (one word per line, e.g.
`- der Bahnhof — la stazione`).

Google Sheets (`services/sheets.py`: `SheetsService`, alias
`GoogleSheetsStorage`) remains as the single-learner rollback:
context in the block from cell A10 downwards, exercise in cell
Z10, streak as JSON in cell E10, the last daily-exercise run
date in cell F10, conversation history as JSON in cell J10 and
conversation status in cell K10.

Backend selection via environment:

- `STORAGE_BACKEND` — `oracle` (default) or `sheets` (rollback:
  set it and restart the bot).
- If Oracle is selected but its configuration below is absent,
  the bot logs critically and falls back to Sheets, so deploying
  before the server is configured cannot take the bot down. Once
  the configuration is present, Oracle is used and errors surface
  in the logs; the explicit `sheets` switch is the rollback.

### Activating Oracle on the server (operator runbook)

Do this **before** merging/deploying a version that defaults to
Oracle. Secret values live in OCI Vault and are fetched by the
bot instance at startup via instance principal
(`services/vault_secrets.py`), kept in memory only — never
written to `.env`, disk, or logs, and never in this repository
or in chat. The non-secret configuration — the backend switch,
the wallet directory, and the Vault secret OCIDs (identifiers,
not secrets) — is provisioned on deutsch-ff in
`/var/lib/ocarun/deutsch-vault.env` and read by `config.py` as
fallback defaults, so **no manual `.env` edit is needed** to
activate Oracle. A value set explicitly in the environment or
`.env` always wins over that file (see the rollback in step 7).
The file path can be overridden with `DEUTSCH_VAULT_ENV_FILE`;
a missing file is ignored.

1. Create a dedicated database user (not `ADMIN`), e.g.
   `deutsch_app`, with `CREATE SESSION` plus DML rights only on
   the Deutsch tables (OCI console SQL worksheet or SQLcl, as
   `ADMIN`). Choose its password yourself; it goes into Vault
   (step 3), not `.env`. Note the tables themselves live in the
   `ADMIN` schema, not in `deutsch_app`'s schema, and the code
   uses unqualified table names — so every pooled connection
   runs `ALTER SESSION SET CURRENT_SCHEMA=ADMIN` on creation
   (the pool's `session_callback` in
   `services/oracle_storage.py`). Without that, `deutsch_app`
   cannot resolve the table names. If the tables ever move to
   another schema, set the non-secret `ORACLE_DB_SCHEMA`
   environment variable (default `ADMIN`); it is not a secret
   and does not go in Vault.
2. Download the wallet for the database from the OCI console
   (DB Connection → Download wallet) and place it on the bot
   server (deutsch-ff). It is provisioned at
   `/var/lib/ocarun/deutsch-wallet/` (owned by `ocarun`, with an
   ACL granting the bot's `ubuntu` user read/traverse only and
   no access for others); `ORACLE_WALLET_DIR` in step 5 points
   there. The deploy workflow copies only code and never
   touches the wallet, the provisioned env file, or `.env`.
3. Set up OCI Vault (one-time, in the OCI console):
   - Create a vault `deutsch-vault` with a **software** master
     encryption key (free; no HSM needed).
   - Create four secrets in it, holding the values as plain
     text: `deutsch-oracle-db-user` (e.g. `deutsch_app`),
     `deutsch-oracle-db-password`, `deutsch-oracle-db-dsn`
     (the alias from the wallet `tnsnames.ora`, e.g.
     `deutschdb_tp`), and `deutsch-oracle-wallet-password`.
     Note each secret's OCID for step 5.
   - Create a dynamic group `deutsch-bot` matching **only**
     the bot instance deutsch-ff, e.g. matching rule
     `instance.id = '<deutsch-ff-instance-ocid>'`. Do not add
     other instances: membership is what grants Vault access.
   - Add a policy letting that group read only this vault's
     secret bundles, e.g.:
     `Allow dynamic-group deutsch-bot to read secret-bundles in compartment <compartment-name> where target.vault.id = '<deutsch-vault-ocid>'`
     (policy propagation can take a few minutes).
4. The database firewall (ADB ACL) must whitelist the bot
   instance's public IP.
5. Provision the non-secret config on deutsch-ff at
   `/var/lib/ocarun/deutsch-vault.env` (owned by `ocarun`, ACL
   granting `ubuntu` read only, no access for others). This is
   already done on deutsch-ff with the real secret OCIDs from
   step 3, so merging needs **no manual `.env` edit**:

   ```
   STORAGE_BACKEND=oracle
   ORACLE_DB_SCHEMA=ADMIN
   ORACLE_WALLET_DIR=/var/lib/ocarun/deutsch-wallet
   ORACLE_DB_USER_SECRET_OCID=ocid1.vaultsecret.oc1.<region>.<...>
   ORACLE_DB_PASSWORD_SECRET_OCID=ocid1.vaultsecret.oc1.<region>.<...>
   ORACLE_DB_DSN_SECRET_OCID=ocid1.vaultsecret.oc1.<region>.<...>
   ORACLE_WALLET_PASSWORD_SECRET_OCID=ocid1.vaultsecret.oc1.<region>.<...>
   ```

   `config.py` parses this file as plain `KEY=value` text (no
   shell execution, allowlisted non-secret keys only) and uses
   it as fallback defaults: any of these keys set explicitly in
   the environment or in `/home/ubuntu/bot-gemini/.env` takes
   precedence over the file.

   `ORACLE_POOL_MAX` is optional (default 10, capped at 12 in
   code so two instances stay under the free-tier database's
   30-session limit), and
   `ORACLE_DB_SCHEMA` is optional too (default `ADMIN`, the
   schema owning the tables — see step 1). No secret
   values go in the provisioned file or `.env`. For local development without Vault,
   the explicit `ORACLE_DB_USER` / `ORACLE_DB_PASSWORD` /
   `ORACLE_DB_DSN` / `ORACLE_WALLET_PASSWORD` environment
   variables still work: a value whose secret OCID is unset,
   or whose Vault fetch fails, falls back to the explicit
   environment value. If neither source provides the required
   values, the bot logs critically and falls back to Sheets,
   as before.
6. Merge/deploy (the deploy pip-installs `requirements.txt`,
   which includes `oracledb` and `oci`), then verify: journal
   shows `Loaded Oracle configuration from OCI Vault: ...` and
   `Storage backend: Oracle Autonomous Database.` with no
   critical fallback line; in Telegram send `/start`
   (registered as `free`, welcome message), `ancora` (exercise
   flow), and `conversation` then `stop` (per-user conversation
   state).
7. Rollback if anything misbehaves: set `STORAGE_BACKEND=sheets`
   in `/home/ubuntu/bot-gemini/.env` and
   `sudo systemctl restart geminibot`. Because explicit `.env`
   values win over the provisioned file, this overrides its
   `STORAGE_BACKEND=oracle` — the provisioned file does not need
   to be touched. (Removing the `.env` line and restarting
   returns to Oracle.) No re-registration of the Telegram
   webhook is needed either way.

**Rotating a secret:** update the value in the DB (or download
a fresh wallet for a new wallet password), create a new version
of the corresponding Vault secret, then restart the bot — the
fetch happens once at startup, so a restart is what picks the
new value up. The secret OCID does not change across versions,
so neither `.env` nor the provisioned file needs an edit. Delete/disable the old secret version
once the bot is verified on the new one.

## Teacher framing and word of the day

Every AI prompt that uses the learning context (daily/`ancora`
exercise, conversation, `text`, `flashcards`, `audio`,
correction) is framed at prompt-assembly time with a teacher
sentence naming the user's level from the DB
(`users.level_code`, fallback A1; Sheets rollback, which has
no per-user level, uses the configurable `DEFAULT_LEVEL`,
default A1): the AI is a German teacher preparing the student
to pass the certificate exam for that level, so exercises are
generated automatically at the right level. The sentence is
**not** stored in the DB — `context_levels` and
`users.personal_context` stay pure word lists.

**Word-of-the-day pool (migration 0011).** The word is no
longer generated per user: a **midnight job** (00:00
Europe/Zurich, plus a startup catch-up) generates **20
different words once** — shared by everyone,
level-independent — in one batch Gemini call and stores them
in `word_of_day_pool`. Each user walks the pool with
`users.word_of_day_index` (1..20, wrapping): the morning
word and every manual **`word`** / `/word` ask increment the
index and serve the next pre-generated entry instantly. A
day therefore costs one batch call total instead of two
Gemini calls per user per word; the tradeoff is that users
share the same 20 words (in different order/position). The
message carries Italian translation, etymology, derivations
and examples. Manual `ancora` does not send a word. If the
pool is missing/stale (midnight job failed, deploy ahead of
the migration, Sheets rollback), the ask ensures the pool
first and otherwise falls back to the old single-word
on-demand generation — never silent, and a word failure
never blocks the exercise. The morning word/date are still
recorded per user (`users.last_word_of_day` +
`last_word_of_day_date`, migration `0006_word_of_day`) so a
morning retry does not send a second word; a manual word
updates only the value, never the date. Inside conversation
mode, `word` is a conversation reply like every other
command word.

**Exercise text only.** The daily-exercise prompt requires
Gemini to reply with ONLY and EXCLUSIVELY the text to
translate (parenthetical German equivalents included) — no
title, header or introduction — and
`services/exercise_text.py` deterministically strips any
header/intro lines that still slip through.

**Ancora button + always-ready text.** After a correction,
an inline **✏️ Ancora** button offers the next exercise in
one tap. The **`text`** command follows the next-exercise
pattern: one reading per user is stored ready in `next_text`
(migration 0011), consumed instantly, and replenished
asynchronously; an empty/failed slot falls back to
synchronous generation, never an empty reply. The `lezione`
prototype card keeps only its **Quiz** button.

## Always-ready next exercise and morning send

With the Oracle backend there is **no 04:00 pre-generation
job** anymore. Instead each user always has the next
exercise ready in the DB (`next_exercise`, migration 0010,
one row per user):

- **After a reply** to an exercise (correction flow — which
  no longer generates a PDF study guide), the following
  exercise is generated asynchronously and stored ready.
  The same happens after an exercise is consumed. One
  in-flight generation per chat (duplicate guard); a ready
  row is never regenerated; a failure is logged, recorded
  as `failed`, and retried on the next trigger. Generation
  never blocks the correction reply.
- **Sent-daily sweeper (migration 0014).** Every instance
  sweeps every 30 minutes (48 runs/day; when nobody is due
  it is one cheap claim query) and atomically claims
  eligible `sent_daily` rows — status null or stale
  `processing` lease (>15 min), `last_sent_at` null or >23h
  old, `failed_count < 30`, tier not blocked, local time
  at/after `MORNING_TIME` — with `SELECT ... FOR UPDATE
  SKIP LOCKED` in a short transaction that commits before
  sending, so two instances behind the load balancer never
  send the same user. Attempted chats are excluded for the
  rest of the run; failures retry next sweep. Success is
  judged on the exercise only (word of the day is
  best-effort, its failure never counts); on success
  `last_sent_at` is anchored to the scheduled morning time
  of the send day — not the actual success time — so late
  retries never push tomorrow's send. Exercise failure sets
  status null and `failed_count += 1`; Telegram 403 (bot
  blocked) parks the row at `failed_count = 30` for manual
  check (`SELECT * FROM sent_daily WHERE failed_count >= 30`).
  Send order per user: word of the day (shared midnight
  pool), then the stored ready exercise, then post-send
  steps (current-exercise storage, Friday `pending_context`,
  conversation exit, payment prompt, streak). A ready
  `daily_pregenerated` row from the old 04:00 job is still
  honoured once as a transition fallback.
- **Manual `ancora`** consumes the stored ready exercise
  instantly too (no word of the day).
- **Fallback:** when the slot is empty/`failed` (new user,
  async generation failed), the exercise is generated
  synchronously on demand — never an empty or silent reply;
  a brief Italian error is sent only if generation truly
  fails. After every successful consumption the following
  exercise is queued asynchronously again.
- **Startup:** one sweeper pass runs immediately (safe at
  any hour: it only claims eligible rows at/after
  `MORNING_TIME`); there is no separate catch-up path.

Configuration via environment: `TIMEZONE` (default
`Europe/Zurich`), `MORNING_TIME` (default `07:00`),
`PREGEN_CHUNK_SIZE` (legacy env name, no longer used by the
sweeper). `PREGENERATE_TIME` / `PREGEN_ENABLED` /
`PREGEN_CONCURRENCY` are gone with the 04:00 job.

**Audio file_id cache (migration 0012).** Exercise audio is
generated only on the first **`audio`** request for the
current exercise — never pre-generated, MP3 held in memory
only for the upload. Telegram keeps the file; the bot stores
only its `file_id` + exercise hash + caption
(`users.audio_file_id` / `audio_exercise_hash` /
`audio_caption`). Repeat requests resend by `file_id` with no
Gemini/TTS call; a new exercise clears the cache, and a stale
`file_id` resend failure regenerates and overwrites. Sheets
rollback keeps an in-process cache.

**Word-pool claim (migration 0016).** Before generating the
midnight pool an instance inserts today's row into
`word_pool_claims`; the duplicate insert on the other
instance means "already owned, skip", and a claim older than
10 minutes can be taken over conditionally (owner crashed).
Deploying ahead of 0016 is safe: the missing table is logged
and generation proceeds without a claim, as before.

**Migrations:** apply `db/migrations/0010_next_exercise.sql`,
`db/migrations/0011_word_pool_next_text.sql`,
`db/migrations/0012_audio_file_id_cache.sql` and
`db/migrations/0014_sent_daily.sql` as `ADMIN` (idempotent).
Apply 0014 before/with deploy: without `sent_daily` the
sweeper logs critically and sends nothing (by design — an
unclaimed fan-out could duplicate across instances).

**Rollback:** `STORAGE_BACKEND=sheets` + restart returns to
the original single-chat morning task (fresh generation, no
stored next exercise); the tables can be left in place.

## Conversation mode

Typing `conversation` starts a conversation exercise: the
chat's status becomes `CONVERSATION` (stored per user through
the storage service; cell K10 in the Sheets rollback) and Gemini
introduces a real-life scenario and a fake person to talk to
(e.g. a barista in a Zurich café). The person's first German
sentence arrives as audio, with the written sentence and its
Italian translation hidden in a Telegram spoiler — listen
first, tap to reveal if needed.

While in conversation mode, every message is a reply in the
conversation (including words that are commands outside the
mode, such as `ancora`); only `conversation` (restart with a
new scenario) and `stop` (end the mode) are treated as
commands. Each reply gets a German-teacher correction in
Italian, then the fake person's next sentence as audio with
hidden translation. The last 7 messages are kept as history
per user through the storage service (cell J10 in the Sheets
rollback, as JSON) so Gemini can stay in character.

The mode ends on `stop` or when the automatic daily exercise
is sent; a manual `ancora` run does not end it. Status and
history are cleared on exit, so each conversation starts
clean.

The storage interface is chat_id-aware
(`get/set_conversation_status`, `get/set_conversation_history`)
and the Oracle backend keeps them per chat; the Google Sheets
cells J10/K10 are single-learner globals, like the other cells.

## Access and plans

Every incoming message is checked by an access service
(`services/access.py`): given the sender's `chat_id` it returns the
chat's plan — `free`, `paying`, or `blocked`. Blocked chats get no
response features at all; free and paying chats can use all current
features, and paying chats can also use paying-only features.

With the Oracle backend the tier comes from the user's database
row (`DbAccessService`; `paying` only while `tier_expires_at` is
in the future, unknown chats are `free` until `/start` registers
them). With the Sheets rollback every chat is `free`, the
original behaviour. To change the policy, implement
`AccessService` and return it from
`create_default_access_service()` in `services/__init__.py`.

The message `test pay` is a paying-only test feature: paying chats
get a success message, everyone else gets a message explaining that
the feature is for paying customers and what their current plan is.

## Payments

After the automatic morning exercise is sent, the bot checks the
chat's plan with the access service and, if the chat is on the
`free` plan, sends a request to subscribe for **€5/month**.
Paying chats are never asked, and a payment failure never fails
the morning exercise — it is logged and the run still completes.
A manual `ancora` run does not repeat the request.

All payments go through an interface, `PaymentService`
(`services/payment.py`), which returns a checkout (URL, €5,
EUR, monthly). Callers (the bot and the handlers) only use that
interface.

The default implementation is fake (`FakePaymentService`): it
returns a clearly fake `example.com` checkout link and never
takes money. It is the default on purpose — `create_default_payment_service()`
always returns it.

A second implementation uses Stripe (`StripePaymentService`): it
creates a real Stripe Checkout Session in subscription mode for
the €5/month price. It is **not** the default and must stay
opt-in until the server can handle Stripe webhooks: without a
webhook endpoint there is nothing that turns a completed payment
into a `paying` tier in the access service, so a Stripe checkout
today would take money without unlocking anything. The Stripe
SDK is also imported lazily, so the bot starts fine without it,
and a missing SDK or missing `STRIPE_API_KEY` / `STRIPE_PRICE_ID`
raises a clear error only when a checkout is requested.

To enable Stripe later:

1. `pip install stripe` (deliberately not in `requirements.txt`
   yet) and set `STRIPE_API_KEY`, `STRIPE_PRICE_ID`,
   `STRIPE_SUCCESS_URL` and `STRIPE_CANCEL_URL`.
2. Implement a webhook endpoint that listens for Stripe
   subscription events and updates the chat's tier to `paying`.
3. Only then switch the bot to it via
   `create_payment_service(provider="stripe")` in
   `services/__init__.py` and deploy.

## Website and Telegram webhook

The landing page (`services/website/index.html`, a single
self-contained HTML file) and the Telegram webhook endpoint are
served by the bot process itself (`services/website.py`,
standard library only): at startup the bot starts the HTTP
server in a daemon thread, so every instance running the bot
can also serve the site behind the load balancer. The server
always runs — it carries the bot's only update-delivery
mechanism.

- `GET /` (and `/index.html`) — the landing page
- `GET /healthz` — `200 ok`, for load-balancer health checks
- `POST /telegram/webhook` — Telegram updates (see below)
- anything else — `404`

Configuration via environment:

- `WEBSITE_PORT` — port to bind on `0.0.0.0` (default: `6767`,
  the load-balancer backend/health-check port)

A failure to bind the port is logged critically and never
crashes the bot: the scheduler (morning exercise) keeps
running and Telegram retries deliveries until the problem is
fixed and the bot restarted. Note the host firewall still has
to allow inbound traffic on the port for the load balancer to
reach it.

## Telegram updates: webhook only

The bot receives updates exclusively via webhook
(`services/telegram_webhook.py`); long polling was removed
after the cutover on 2026-12-14 and there is no mode switch or
fallback. The same HTTP server that serves the website mounts
`POST /telegram/webhook` on the same port (6767), so the load
balancer's 443 → 6767 routing carries both and port 8080 stays
free for certificate renewal. Load-balancer path routing sends
`/telegram/*` only to instance(s) running the bot — the
website-only second instance must never receive webhook POSTs.
Updates are dispatched to the same handlers as every feature
(access check, commands, conversation mode, correction flow,
streak); scheduling of the morning exercise is independent of
update delivery. Telegram's
`X-Telegram-Bot-Api-Secret-Token` header is compared (constant
time) against the configured secret — anything else gets
`403`. Malformed JSON gets `400`, duplicate `update_id`
deliveries (Telegram retries) are acknowledged (`200`) but
dispatched only once, and the response is sent immediately
while handlers run in a thread. Dedupe is cross-instance
(migration 0015): with the Oracle backend each `update_id` is
inserted into `processed_updates` before processing — the
primary key makes the insert atomic, so a retry landing on
the other instance behind the load balancer is dropped too.
An in-memory guard in front makes same-instance retries cost
no DB query; if the DB is unreachable the bot logs critically
and falls back to in-memory dedupe only (never rejecting the
delivery). No queue and no polling: processing stays in the
webhook request. Rows older than 7 days are deleted by a
daily 03:30 cleanup job. Sheets rollback keeps the in-memory
guard alone. Apply
`db/migrations/0015_processed_updates.sql` as `ADMIN`
(idempotent) before/with deploy; deploying ahead of it
degrades to in-memory dedupe with critical logs.

After dedupe, before dispatch, a per-chat token-bucket rate
limiter (`services/rate_limit.py`) drops updates from a chat
sending faster than any legitimate learning flow: messages
burst 5, refill 1 token / 3s (`RATE_LIMIT_BURST`,
`RATE_LIMIT_REFILL_SECONDS`); inline-button callbacks have
their own bucket, burst 20, refill 1 / 0.5s
(`RATE_LIMIT_CALLBACK_BURST`,
`RATE_LIMIT_CALLBACK_REFILL_SECONDS`), so flashcard flipping
is never throttled. Over-limit updates are silently dropped
(logged with the chat_id, still answered `200` so Telegram
does not retry). In-memory per instance: with two instances
the effective limit doubles, which is fine for abuse /
double-tap protection.

Configuration via environment (same mechanism as
`TELEGRAM_TOKEN`: the server environment / `.env`, never the
repository):

- `TELEGRAM_WEBHOOK_SECRET` — required; 1–256 characters of
  `A-Z a-z 0-9 _ -`. Generate a random value and set it only in
  the server environment. If it is missing the bot stays up
  (website, `/healthz` and scheduler keep working) but the
  webhook endpoint fails closed with `503` and a critical log
  line until the secret is set and the bot restarted.
- `TELEGRAM_WEBHOOK_URL` — public URL registered with Telegram
  (default `https://144-24-237-80.sslip.io/telegram/webhook`).

`TELEGRAM_UPDATE_MODE` and `WEBSITE_ENABLED` no longer exist;
if they are still in the server `.env` they are ignored and can
be removed manually.

### Registration (operator CLI)

The webhook is registered with Telegram once; registration
persists across restarts and deploys, so merging/deploying
needs no re-registration. Re-register only if the public URL,
the secret or `allowed_updates` changes — `callback_query`
was added for the demo quiz's inline-keyboard buttons, so
after deploying that, run `register` once or button taps are
never delivered. Re-register only once the endpoint is
reachable through the load balancer (verify: `GET /healthz`
answers `200`, and a `POST /telegram/webhook` without the
secret header answers `403`):

```bash
set -a; source .env; set +a
python -m services.telegram_webhook register
python -m services.telegram_webhook info   # URL, no last_error_message
python -m services.telegram_webhook delete # stops all update delivery
```

Rollback from a bad deploy is redeploying the previous
version; there is no polling mode to fall back to.

## Telegram UX: command menu, keyboards, progress card

Cheap discoverability/navigation wins (`services/telegram_ux.py`),
all best-effort: a failure in any of them is logged and never
breaks the exercise, conversation or correction flow.

- **Command menu**: at startup the bot registers its commands
  in Italian (`setMyCommands`, default + all-private-chats
  scopes, with and without `language_code="it"`) and sets the
  menu button to open the command list. Chats whose DB role
  reaches admin additionally get a per-chat scope that lists
  `/logs` (also refreshed when an admin sends `/start`, so a
  promotion needs no restart). Scopes only control what the
  menu shows; `/logs` authorization still checks the DB role
  on every call.
- **Reply keyboards**: a persistent home keyboard
  (📚 Lezione · ✏️ Esercizio · 🎧 Audio · 💬 Conversazione ·
  ✨ Parola · 🃏 Flashcards · 🔥 Streak · ❓ Aiuto) after
  `/start`, help, the morning/`ancora` exercise and the end of
  a conversation, so nobody has to remember command words.
  During a conversation the keyboard becomes ⏹ Stop / 💡 Aiuto;
  Hint deterministically reveals the last assistant sentence +
  translation from stored history (no AI call). Inside
  conversation mode home labels are conversation replies, like
  every other command word. An umlaut keyboard helper
  (ä/ö/ü/ß) exists for future fill-in-the-blank exercises.
- **Flashcards with buttons**: `flashcards` generates a set
  as structured JSON from Gemini
  (`{"cards": [{"front", "back", "example"}]}`, legacy
  free-text replies still parsed as fallback) and shows one
  card at a time, edited in place: 👁 Mostra soluzione /
  🙈 Nascondi toggles that card's solution only, ⬅️/➡️ move
  between cards (solution hidden again), with progress,
  🔁 Ricomincia and 🆕 Nuove flashcards. This replaces the
  old spoiler message, where one tap revealed every solution
  and they could not be re-hidden without leaving the chat.
  Card sets are DB sessions (`flashcard_sessions`, migration
  `db/migrations/0013_flashcard_sessions.sql`, idempotent;
  sessions older than 7 days are pruned), so buttons keep
  working across restarts; the Sheets rollback keeps sessions
  in process memory. Buttons carry only
  `fc:<session>:<index>:<revealed>:<action>`; no webhook
  re-registration is needed (`callback_query` already allowed).
- **Chat actions**: `typing` before Gemini work,
  `upload_voice` before TTS audio.
- **Reactions / effects**: ✅ reaction on a correct demo-quiz
  answer, 🔥 on streak milestones (7/30/100). Sending
  reactions needs no extra webhook update kind, so **no
  webhook re-registration** is needed for this change
  (`allowed_updates` stays `["message", "callback_query"]`).
  Message effects for milestones are config-gated:
  `TELEGRAM_MESSAGE_EFFECT_ID` is empty by default (plain
  messages) because effect ids are opaque client strings;
  set an id you have seen work and a rejected effect still
  falls back to the plain message.
- **Pinned progress card**: level, streak, plan and
  next-action inline buttons (Esercizio / Lezione / Quiz /
  Conversazione), created on `/start`, refreshed after the
  morning exercise, a correction and `streak`, and on demand
  with `/progress`. Oracle persists the card's message id in
  `users.pinned_progress_message_id` (migration
  `db/migrations/0009_pinned_progress.sql`, idempotent; apply
  as `ADMIN` before deploying — deploying first just sends
  the card unpinned until applied) and pins it; a card the
  user deleted is recreated. The Sheets rollback has no
  per-user storage for the id, so the card is sent unpinned
  and edited via an in-process cache.
- **Deep links**: `/start` payloads are validated against
  Telegram's start-parameter rules (`A-Z a-z 0-9 _ -`, max 64
  chars) and routed after registration/welcome:
  `lesson_<slug>` opens the lesson card, `ref_<code>` thanks
  the invitee, `claim_<token>` is recognised but **never
  redeemed from the link alone** (granting a paid tier needs
  the future payment-claim flow), anything invalid still
  registers the user and says the link was not valid.
- **Lesson pilot** (`lezione` / `/lezione`): a static rich
  grammar card (Perfekt haben/sein, monospace conjugation
  table, expandable blockquote with the typical Italian
  mistake) with Quiz/Esercizio inline buttons and a plain-text
  fallback if the markup is rejected. Static content like the
  demo quiz; DB-stored lessons/exercises are the next step.

## Demo quiz (`demoquiz`, hidden)

`demoquiz` (or `/demoquiz`) sends a fake, static 3-question
A2 multiple-choice quiz (`handlers/demo_quiz.py`) to evaluate
the UX of a future deterministic learning path: inline
keyboard buttons, immediate pre-written feedback per answer
(including why each specific wrong answer is wrong),
progress, final score and restart. No AI call, no DB state —
question and score travel in the buttons' `callback_data`.
Not listed in the `?` help; inside conversation mode it stays
a conversation reply. Button taps arrive as `callback_query`
updates, so the webhook registration must include them in
`allowed_updates` (see Registration above).

## Temporary `/logs` command (admin-only, remove after debugging)

`/logs [n]` sends the last `n` journald lines of the bot
service (default 100, max 500) to the requesting chat, so
debugging does not require SSH. Only chats whose DB role
value reaches admin may use it. Roles live in the DB
`roles` table (migration `0008_roles`): `user` = 100,
`admin` = 9999; `users.role_code` references it and new
registrations default to `user`. Authorization compares
numeric values (`role_value >= 9999`), denial is silent, and
a DB error denies (fail closed). The Sheets rollback has no
roles (value 0), so `/logs` is disabled there. Log text is
still redacted (bot token, webhook secret, API keys,
passwords and similar patterns are masked) before sending, a
per-chat 10-second cooldown and a cap of 2 concurrent
fetches limit abuse, and the command is not listed in the
public `?` help. Long output arrives as a `.txt` document,
shorter output as `<pre>` messages. The command is handled
on a webhook fast path before the normal handler pool, so a
stuck Gemini/DB handler does not block it.

Promote or demote a user in SQL (as `ADMIN`):

```sql
UPDATE users SET role_code = 'admin' WHERE chat_id = <id>;  -- promote
UPDATE users SET role_code = 'user'  WHERE chat_id = <id>;  -- demote
COMMIT;
```

**Remove it as soon as the bot is stable** (delete
`services/admin_logs.py` and `tests/test_admin_logs.py`, its
routing in `bot.py` / `handlers/telegram.py`, and the
`LOG_SERVICE_NAME` setting in `config.py`).

Activation on the server: the bot's service user (`ubuntu`)
must be able to read the journal --
`sudo usermod -aG systemd-journal ubuntu` -- then restart
`geminibot` (the deploy does this) and send `/logs` (or
`/logs 200`) in Telegram. No `.env` change is needed.

`LOG_SERVICE_NAME` overrides the systemd unit whose journal is
read (default `geminibot`). `journalctl` runs without a shell
with a fixed argument list and a 10-second timeout; the only
user input is the clamped line count.

## Running tests

From the repository root:

```bash
pip install -r requirements.txt
python -m unittest discover -s tests
# or: pytest tests
```

Each test file also runs on its own (e.g. `python -m unittest tests.test_help`).
External libraries are stubbed only when they are not installed
(`tests/stubs.py`); with the dependencies installed the tests use
the real libraries.
