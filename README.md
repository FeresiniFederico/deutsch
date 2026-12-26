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

The sole implementation is the multi-user Oracle Autonomous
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
  the common list under `Parole personali:`. The daily/`traduzione`
  exercise, conversation mode, `text`, `flashcards` and the
  `context` command all use this same merged string. The
  `context` command renders it as a rich browser (tabs
  Livello/Personali, a native Telegram rich-message
  Tedesco/Italiano table with readable text-row fallback,
  Modifica button, pagination, regex search) instead of
  dumping the blobs.
- If the common list for a level is empty, missing, or still a
  `TBD:` placeholder, the bot logs a warning and falls back to
  a short built-in default word list for that level, so
  `get_context` never returns empty and `traduzione` never fails
  silently. The personal blob is only changed by the user
  (e.g. `/parola`); exercises never append to it.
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

There is **no fallback backend** (the Google Sheets rollback
was removed on 2026-12-16): if the Oracle configuration below
is absent -- Vault unreachable/unconfigured and no explicit
`ORACLE_DB_*` env values -- the bot logs critically and exits
at startup (`StorageConfigError`), so systemd restarts it and
`/healthz` stays down until the configuration is fixed. It
never serves stale single-learner state. A stale
`STORAGE_BACKEND` line in `.env` or the provisioned file is
ignored and can be deleted.

### Activating Oracle on the server (operator runbook)

Secret values live in OCI Vault and are fetched by the
bot instance at startup via instance principal
(`services/vault_secrets.py`), kept in memory only — never
written to `.env`, disk, or logs, and never in this repository
or in chat. The non-secret configuration — the wallet directory and the
Vault secret OCIDs (identifiers,
not secrets) — is provisioned on deutsch-ff in
`/var/lib/ocarun/deutsch-vault.env` and read by `config.py` as
fallback defaults, so **no manual `.env` edit is needed** to
activate Oracle. A value set explicitly in the environment or
`.env` always wins over that file.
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
   values, the bot logs critically and exits (fail closed).
6. Merge/deploy (the deploy pip-installs `requirements.txt`,
   which includes `oracledb` and `oci`), then verify: journal
   shows `Loaded Oracle configuration from OCI Vault: ...` and
   `Storage backend: Oracle Autonomous Database.` with no
   critical missing-config line; in Telegram send `/start`
   (registered as `free`, welcome message), `traduzione` (exercise
   flow), and `conversation` then `stop` (per-user conversation
   state).
7. Rollback from a bad deploy is redeploying the previous
   version. There is no storage rollback: Oracle is the only
   backend, and a misconfigured instance exits instead of
   serving stale state (see Storage above).

**Rotating a secret:** update the value in the DB (or download
a fresh wallet for a new wallet password), create a new version
of the corresponding Vault secret, then restart the bot — the
fetch happens once at startup, so a restart is what picks the
new value up. The secret OCID does not change across versions,
so neither `.env` nor the provisioned file needs an edit. Delete/disable the old secret version
once the bot is verified on the new one.

## Teacher framing and word of the day

Every AI prompt that uses the learning context (daily/`traduzione`
exercise, conversation, `text`, `flashcards`, `audio`,
correction) is framed at prompt-assembly time with a teacher
sentence naming the user's level from the DB
(`users.level_code`, fallback A1): the AI is a German teacher preparing the student
to pass the certificate exam for that level, so exercises are
generated automatically at the right level. The sentence is
**not** stored in the DB — `context_levels` and
`users.personal_context` stay pure word lists.

**Shared word queue (migration 0025).** About **100 words**
are pre-generated and consumed by all customers through one
**monotonic counter that never resets**: each morning word
and every manual **`word`** / `/word` ask advances the
counter and serves that entry instantly, costing no Gemini
call. Words are sampled evenly from every available CEFR
context level (25 each from A1/A2/B1/B2 today; C1/C2 join
once seeded), shuffled, and explained by Gemini in batch
calls of 20 — Gemini does not choose the words, and
personal-context words are not in the shared queue. When
**20 or fewer remain**, refill appends the next 100 in the
background (one instance claims the refill lease; the other
skips). Consumed rows are pruned keeping the last 100 as an
emergency reservoir: if generation fails or is slow and the
queue runs out, customers get repeats from that reservoir
served from DB — never a wait, never per-request Gemini —
and normal service resumes automatically when a refill
lands. There is no midnight job and no date logic. The
message carries Italian translation, etymology, derivations
and examples. Manual `traduzione` does not send a word. The
morning word/date are still recorded per user
(`users.last_word_of_day` + `last_word_of_day_date`,
migration `0006_word_of_day`) so a morning retry does not
send a second word; a manual word updates only the value,
never the date. Inside conversation mode, `word` is a
conversation reply like every other command word. Deploying
ahead of migration 0025 degrades to single-word generation
until it is applied as ADMIN; the first queue bootstrap then
generates 100 words in five batch calls.

**Exercise text only.** The daily-exercise prompt requires
Gemini to reply with ONLY and EXCLUSIVELY the text to
translate (parenthetical German equivalents included) — no
title, header or introduction — and
`services/exercise_text.py` deterministically strips any
header/intro lines that still slip through.

**Correction comparison table.** Gemini returns each corrected
sentence as structured items (Italian sentence, student answer,
correction, explanation). The bot renders the Italian sentence
in a quote, the student answer and correction side by side in a
native Telegram rich-message table, and the explanation below
the table. If rich delivery is unavailable or definitely
rejected, the same items fall back to the previous stacked
Tua risposta / Correzione / Spiegazione text layout.

**Traduzione button + always-ready text.** After a correction,
an inline **✏️ Traduzione** button offers the next exercise in
one tap. The **`text`** command follows the next-exercise
pattern: one reading per user is stored ready in `next_text`
(migration 0011), consumed instantly, and replenished
asynchronously; an empty/failed slot falls back to
synchronous generation, never an empty reply.

## Always-ready next exercise and morning send

There is **no 04:00 pre-generation job** anymore. Instead each user always has the next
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
  Send order per user: word of the day (shared queue), then the stored ready exercise, then post-send
  steps (current-exercise storage, streak). Mode status
  decides the landing view: already in `traduzione` the
  workflow is unchanged; idle becomes `traduzione` (same
  view as tapping the Traduzione button); in any other
  mode (`lezioni`/`conversation`) the status is left
  untouched and the exercise is followed by an inline
  **Comincia traduzione** button that switches exactly
  like the Traduzione button (resending the exercise). A ready
  `daily_pregenerated` row from the old 04:00 job is still
  honoured once as a transition fallback.
- **Manual `traduzione`** consumes the stored ready exercise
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
`file_id` resend failure regenerates and overwrites. Deploying
ahead of migration 0012 keeps an in-process cache.

**Migrations:** apply `db/migrations/0010_next_exercise.sql`,
`db/migrations/0011_word_pool_next_text.sql`,
`db/migrations/0012_audio_file_id_cache.sql` and
`db/migrations/0014_sent_daily.sql` as `ADMIN` (idempotent).
Apply 0014 before/with deploy: without `sent_daily` the
sweeper logs critically and sends nothing (by design — an
unclaimed fan-out could duplicate across instances).

## Conversation mode

Typing `conversation` starts a conversation exercise: the
chat's status becomes `CONVERSATION` (stored per user through
the storage service) and Gemini
introduces a real-life scenario and a fake person to talk to
(e.g. a barista in a Zurich café). The person's first German
sentence arrives as audio, with the written sentence and its
Italian translation hidden in a Telegram spoiler — listen
first, tap to reveal if needed.

While in conversation mode, every message is a reply in the
conversation (including words that are commands outside the
mode, such as `traduzione`); only `conversation` (restart with a
new scenario) and `stop` (end the mode) are treated as
commands. Each reply gets a German-teacher correction in
Italian, then the fake person's next sentence as audio with
hidden translation. The last 7 messages are kept as history
per user through the storage service so Gemini can stay in
character.

The mode ends on `stop` (idle, 8 home buttons restored).
The automatic morning exercise does not end it: it arrives
with an inline **Comincia traduzione** button, and only
tapping it (or exiting) leaves the mode; a manual
`traduzione` inside the mode is a conversation reply.
History is cleared on exit, so each conversation starts clean.

The storage interface is chat_id-aware
(`get/set_conversation_status`, `get/set_conversation_history`)
and keeps them per chat.

## Access and plans

Every incoming message is checked by an access service
(`services/access.py`): given the sender's `chat_id` it returns the
chat's plan — `free`, `paying`, or `blocked`. Blocked chats get no
response features at all; free and paying chats can use all current
features, and paying chats can also use paying-only features.

The tier comes from the user's database row
(`DbAccessService`; `paying` only while `tier_expires_at` is
in the future, unknown chats are `free` until `/start` registers
them). To change the policy, implement
`AccessService` and return it from
`create_default_access_service()` in `services/__init__.py`.

The message `test pay` is a paying-only test feature: paying chats
get a success message, everyone else gets a message explaining that
the feature is for paying customers and what their current plan is.

## Payments

No subscription request is sent after the automatic morning
exercise (removed 2026-12-17: the fake checkout link should not
reach users). The payment interface below remains for the future
real payment channel.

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
(migration 0015): each `update_id` is
inserted into `processed_updates` before processing — the
primary key makes the insert atomic, so a retry landing on
the other instance behind the load balancer is dropped too.
An in-memory guard in front makes same-instance retries cost
no DB query; if the DB is unreachable the bot logs critically
and falls back to in-memory dedupe only (never rejecting the
delivery). No queue and no polling: processing stays in the
webhook request. Rows older than 7 days are deleted by a
daily 03:30 cleanup job. Apply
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
- `GEN_API_KEY` — Gemini API key(s). One key, or several keys
  separated by commas (`GEN_API_KEY=key1,key2,key3`): the same
  variable in `.env` / the Vault secret value, so adding a key
  needs no code or config change beyond appending it to the
  list. Keys are kept in memory and used round-robin -- an
  in-memory counter advances on every Gemini call attempt, per
  instance (each of the two instances rotates independently).
  Logs show only the key position (`key 2/3`), never a key.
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
- **Mode keyboards**: exactly one mode at a time, stored in
  `users.status` (DB, so either instance routes the same):
  `conversation`, `traduzione` (daily/`traduzione` exercise)
  or `lezioni`. Each mode shows only its exit reply keyboard
  below the chat — ⏹ Chiudi conversazione / 💡 Aiuto,
  **Traduco dopo**, **Chiudi lezioni** respectively. Exiting
  (or `/start`, or `stop`) returns to idle: empty status
  and the 8 pinned home buttons restored below the input
  (Lezioni, actual level 🎓, Traduzione, Conversazione,
  Contesto, Parola, Flashcards, Aiuto) -- the keyboard is
  never removed. Legacy labels stay recognised silently. Switching
  modes cleans up the one left (conversation history cleared,
  lesson attempt abandoned); the `/parola` wizard and context
  search keep their own DB state and precedence. Hint
  deterministically reveals the last assistant sentence +
  translation from stored history (no AI call). An umlaut
  keyboard helper (ä/ö/ü/ß) exists for future exercises.
- **Flashcards with buttons**: `flashcards` samples a set
  deterministically from the word-list context
  (`German = Italian` / `- German — Italian` lines, common
  level list + personal list): parse, random sample without
  replacement, no AI request, so a set is instant and free
  (trade-off: no example sentence). One card at a time,
  edited in place: 👁 Mostra soluzione / 🙈 Nascondi toggles
  that card's solution only, ⬅️/➡️ move between cards
  (solution hidden again), with progress, 🔁 Ricomincia and
  🆕 Nuove flashcards. This replaces the old spoiler
  message, where one tap revealed every solution and they
  could not be re-hidden without leaving the chat. Card
  sets are DB sessions (`flashcard_sessions`, migration
  `db/migrations/0013_flashcard_sessions.sql`, idempotent;
  sessions older than 7 days are pruned), so buttons keep
  working across restarts (an in-process cache covers deploy
  ahead of the migration). Buttons carry only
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
- **Level change**: the progress card's 🎓 Cambia livello
  button (or `/livello`) opens an inline CEFR picker
  (A1–C2, current level marked ✅). Tapping a level updates
  `users.level_code`, clears the ready next exercise/text
  (generated at the old level, so the next request
  regenerates at the new one), confirms in Italian and
  refreshes the progress card.
- **Pinned progress card**: level, streak, plan and
  next-action inline buttons (Esercizio / Lezioni / Contesto /
  Conversazione / Cambia livello), created on `/start` and refreshed after the
  morning exercise, a correction and `streak`. `/progress`
  instead sends a fresh status message every time it is asked,
  without pinning or editing the pinned card. Oracle persists the card's message id in
  `users.pinned_progress_message_id` (migration
  `db/migrations/0009_pinned_progress.sql`, idempotent; apply
  as `ADMIN` before deploying — deploying first just sends
  the card unpinned until applied) and pins it; a card the
  user deleted is recreated. Deploying ahead of the migration
  sends the card unpinned, edited via an in-process cache.
- **Deep links**: `/start` payloads are validated against
  Telegram's start-parameter rules (`A-Z a-z 0-9 _ -`, max 64
  chars) and routed after registration/welcome:
  `lezioni_<slug>` opens the lesson chapter list, `ref_<code>` thanks
  the invitee, `claim_<token>` is recognised but **never
  redeemed from the link alone** (granting a paid tier needs
  the future payment-claim flow), anything invalid still
  registers the user and says the link was not valid.
- **Lessons** (`/lezioni`, plain `lezioni` — the only
  lessons command; `/lesson` and `/lezione` no longer exist):
  chapter list for the user's CEFR level as buttons, ✅ on
  completed chapters, all chapters open from the beginning
  (no unlocking, free jumping between topics). A chapter opens
  its DB-stored lesson content with an Exercises button;
  exercises are deterministic (no AI: multiple choice, article,
  fill-blank, conjugation, ordering, translation), corrected
  server-side against stored answers in an attempt session
  (`lesson_attempt_sessions`, migration
  `db/migrations/0017_lessons.sql`). All correct in one run
  marks the chapter ✅ (`user_chapter_progress`); otherwise a
  redo button restarts the set. Content is editable in the DB
  without a deploy: author `db/seeds/lessons.json` and run
  `db/seed_lessons.py` as ADMIN (idempotent MERGE by slug;
  `--validate-only` checks the file, `--unpublish-missing`
  unpublishes removed content). Chapter/exercise `position`
  uses 10-step gaps (10, 20, 30...) so new content can be
  inserted between existing rows (15, 25...) without
  renumbering. Deploying ahead of migration 0017 is safe:
  `/lezioni` answers with a visible "not available yet"
  message until the migration and seed are applied.
- **Personal words** (`/parola`, plain `parola`): a button
  wizard (Aggiungi / Modifica / Elimina / Annulla, Italian UI)
  over the user's personal word list
  (`users.personal_context`, still one single string of
  `German = translation` lines, parsed with the flashcards
  parser). Add asks the German word then the translation,
  previews `German = translation` (Salva / Correggi /
  Annulla) and appends the normalized line. Before adding,
  the word is checked (case-insensitive) against both the
  personal list and the common level list, and the proposed
  translation against the translations already stored after
  the `=` (comma-separated, regex token match): if that
  translation already exists for the word, nothing is
  written and the user is told the word already exists; if
  the word is only in the common list with a different
  translation, the new line is added to the personal list;
  if it is already personal with a different translation,
  the new translation is merged into the personal line
  after the `=`, comma-separated (`A = Ab, Ac`). The check
  runs again at save time. Edit/delete
  are search-first: type a word (or part of it), the
  `(.*)query(.*)` case-insensitive matches (query escaped,
  matched literally; max 20, refine if more) come back as
  buttons. Delete removes the chosen line directly with a
  confirmation message. Edit asks first for the right side
  of `=` (translation), then the left side (German), each
  with a Mantieni uguale button, then applies the change
  and reports old → new, preserving every other line and
  their order. Wizard state is DB-backed, one per
  chat (`personal_word_wizard`, migration
  `db/migrations/0018_personal_word_wizard.sql`, 30-minute
  expiry refreshed per step), so a step started on one
  instance continues on the other. `annulla`, the Annulla
  button, `/start` and the settings/status commands
  (`/livello`, `/progress`, `/lezioni`, `/parola`, help)
  escape the wizard; typed input is intercepted only while a
  wizard is active. Deploying ahead of migration 0018 is
  safe: `/parola` answers with a visible "not available yet"
  message and nothing is intercepted.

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

## Registration guard (admin-only)

`/registeroff` closes new registrations; `/registeron` reopens
them (no-op if already open). Only chats with DB admin role can
run either. State is one `app_settings` row (migration 0021),
shared by both instances. While closed, a chat with no `users`
row is not registered and every message/button tap gets
"Le registrazioni al servizio sono chiuse momentaneamente";
existing users are unaffected.

## Prompt warnings (admin-only)

Traduzione corrections and conversation replies ask Gemini for
a structured `warning` score 1-5 in the same JSON reply (1 =
genuine attempt, 4 = clear manipulation/injection attempt,
5 = malicious); typed lesson answers are deterministic, never
reach Gemini and are not scored. The
customer reply never changes. Scores >= 4 are stored with the
exercise/context and the user's reply in `prompt_warnings`
(migration 0022); `/warnings` (admin role only, also in the
admin command menu) exports the newest 500 as a text file.

## Temporary `/logs` command (admin-only, remove after debugging)

`/logs [n]` sends the last `n` journald lines of the bot
service (default 100, max 500) to the requesting chat, so
debugging does not require SSH. Only chats whose DB role
value reaches admin may use it. Roles live in the DB
`roles` table (migration `0008_roles`): `user` = 100,
`admin` = 9999; `users.role_code` references it and new
registrations default to `user`. Authorization compares
numeric values (`role_value >= 9999`), denial is silent, and
a DB error denies (fail closed). Log text is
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

## Website payments (Telegram Login + Stripe)

Paid plans (Base CHF 7.99/month, Premium CHF 14.99/month) are
sold **only on the website**. The bot never mentions payment:
Telegram requires digital goods sold in a bot to use Telegram
Stars, and steering bot users to a web checkout risks the bot
being blocked. On the site, "Accedi con Telegram" (OIDC) gives
the verified Telegram user id -- in a private chat that equals
the bot's `chat_id`, so no token or chat_id travels in a URL.
The id is kept in a signed HttpOnly session cookie; plan
buttons create a Stripe Checkout Session; the Stripe webhook
(signature-verified, deduped on event id) sets
`tier`/`plan_code`/`tier_expires_at`. Renewals and
cancellations update the same rows.

Until configured, login/checkout/webhook answer 503 and the
site says paid plans are not active yet (fail closed).

Setup (Federico, once a real domain exists -- sslip.io will
not do for login/payment):

1. Apply `db/migrations/0019_plan_code.sql` as ADMIN.
2. @BotFather (mini app) -> bot -> Bot Settings -> Web Login:
   register Allowed URLs `https://<domain>` and
   `https://<domain>/auth/telegram/callback`; copy Client ID
   and Client Secret. Keep RS256 signing.
3. Stripe dashboard: create the webhook endpoint
   `https://<domain>/stripe/webhook` with events
   `checkout.session.completed`, `invoice.paid`,
   `invoice.payment_failed`, `customer.subscription.updated`,
   `customer.subscription.deleted`; copy the signing secret
   and a secret API key. (Prices are created inline at
   checkout; optionally set `STRIPE_PRICE_LOW_ID` /
   `STRIPE_PRICE_HIGH_ID` to pre-created CHF prices.)
4. Set in the server `.env` (both instances):
   `WEBSITE_BASE_URL=https://<domain>`, `SESSION_SECRET=<long
   random>`, `TELEGRAM_OIDC_CLIENT_ID`, `TELEGRAM_OIDC_CLIENT_SECRET`,
   `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`. Restart.
5. Test with Stripe test keys first: login on the site, buy
   Base with a test card, check `users.tier='paying'`,
   `plan_code='low'`; cancel in Stripe and check the tier
   drops at period end.

## Lesson media (audio + skit clip)

Each lesson message ends with **🎧 Ascolta la lezione** and
**🎬 Guarda la scenetta** buttons. The long explanation audio
and the final skit clip live in an OCI Object Storage bucket
(Always Free) under a stable key convention:

```
<level>/<slug>/audio.mp3
<level>/<slug>/scenetta.mp4
```

The bucket's public base URL defaults in `config.py`
(`https://objectstorage.eu-zurich-1.oraclecloud.com/n/zrufax7wpdup/b/deutsch-lesson-media/o`,
bucket `deutsch-lesson-media`, public-read without listing);
`LESSON_MEDIA_BASE_URL` overrides it. The bot downloads a file only when it must
upload it to Telegram; after the first send, Telegram's
`file_id` is cached in the `lesson_media` table (migration
`0026_lesson_media.sql`, apply as ADMIN) and later requests
resend by file_id with no download or re-upload. If Telegram
invalidates a cached file_id, the bot downloads the object
again, sends it fresh and replaces the stored id (one
recovery attempt). Publishing a lesson medium is just:
upload the object under its key — the cache row is created
on first send. Until the bucket/env/migration exist, the
buttons answer "non ancora disponibile" and lessons work as
before.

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
