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
(`services/storage.py`), which covers the learning context and the
current daily exercise. Callers (bot and handlers) only use that
interface.

The default implementation is Google Sheets
(`services/sheets.py`: `SheetsService`, alias `GoogleSheetsStorage`)
— context in the block from cell A10 downwards, exercise in cell
Z10, streak as JSON in cell E10, the last daily-exercise run
date in cell F10, conversation history as JSON in cell J10 and
conversation status in cell K10 — and the behaviour is
unchanged. The streak and
last-run date used to live in a local `last_run.json` file; they
are now read and written through the same interface, with the
streak rules kept in `state.py`.

To migrate to a database or another backend:

1. Implement `StorageService` in a new module.
2. Return it from `create_default_storage()` in `services/__init__.py`.

Nothing else needs to change.

## Conversation mode

Typing `conversation` starts a conversation exercise: the
chat's status becomes `CONVERSATION` (stored through the
storage service; cell K10 in Google Sheets) and Gemini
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
through the storage service (cell J10 in Google Sheets, as
JSON) so Gemini can stay in character.

The mode ends on `stop` or when the automatic daily exercise
is sent; a manual `ancora` run does not end it. Status and
history are cleared on exit, so each conversation starts
clean.

The storage interface is chat_id-aware
(`get/set_conversation_status`, `get/set_conversation_history`)
so a future database backend can keep them per chat; the
Google Sheets cells J10/K10 are single-learner globals, like
the other cells.

## Access and plans

Every incoming message is checked by an access service
(`services/access.py`): given the sender's `chat_id` it returns the
chat's plan — `free`, `paying`, or `blocked`. Blocked chats get no
response features at all; free and paying chats can use all current
features, and paying chats can also use paying-only features.

The default implementation marks every chat as `free`. To change
the policy, implement `AccessService` and return it from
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

## Website

The landing page (`services/website/index.html`, a single self-contained
HTML file) is served by the bot process itself
(`services/website.py`, standard library only): at startup the
bot starts it in a daemon thread, so every instance running the
bot can also serve the site behind the load balancer.

- `GET /` (and `/index.html`) — the landing page
- `GET /healthz` — `200 ok`, for load-balancer health checks
- anything else — `404`

Configuration via environment:

- `WEBSITE_ENABLED` — set to `false` to disable (default: enabled)
- `WEBSITE_PORT` — port to bind on `0.0.0.0` (default: `6767`,
  the load-balancer backend/health-check port for the website)

A failure to bind the port is logged and never crashes the bot:
Telegram handling continues without the website. Note the host
firewall still has to allow inbound traffic on the port for the
load balancer to reach it.

## Telegram updates: polling or webhook

By default the bot receives updates by long polling, exactly as
before. Webhook delivery is implemented
(`services/telegram_webhook.py`) but stays off until the cutover
below: merging/deploying it changes nothing on its own.

In webhook mode the same HTTP server that serves the website
also mounts `POST /telegram/webhook` on the same port (6767), so
the load balancer's 443 → 6767 routing carries both and port
8080 stays free for certificate renewal. Updates are dispatched
to the same handlers polling used (access check, commands,
correction flow, streak); scheduling of the morning exercise is
independent of the update mode. Telegram's
`X-Telegram-Bot-Api-Secret-Token` header is compared (constant
time) against the configured secret — anything else gets `403`.
Malformed JSON gets `400`, duplicate `update_id` deliveries
(Telegram retries) are acknowledged but dispatched only once,
and the response is sent immediately while handlers run in a
thread.

Configuration via environment (same mechanism as
`TELEGRAM_TOKEN`: the server environment / `.env`, never the
repository):

- `TELEGRAM_UPDATE_MODE` — `polling` (default) or `webhook`.
  Webhook mode without a secret, or an unknown value, falls back
  to polling with a loud log line instead of starting deaf.
- `TELEGRAM_WEBHOOK_SECRET` — required in webhook mode; 1–256
  characters of `A-Z a-z 0-9 _ -`. Generate a random value and
  set it only in the server environment.
- `TELEGRAM_WEBHOOK_URL` — public URL registered with Telegram
  (default `https://144-24-237-80.sslip.io/telegram/webhook`).

### Cutover checklist (in order)

Registering the webhook is the **last** step: `setWebhook`
immediately stops `getUpdates` delivery, so doing it before the
endpoint is reachable would break the bot.

1. Merge the website PR, then this webhook PR (deploys restart
   the bot; still polling, no behaviour change).
2. Open inbound TCP 6767 in the host firewall of the bot
   instance (deutsch-ff; needs root/SSH on the instance).
3. Load balancer: point the deutsch-ff backend at
   `10.0.0.216:6767` and add path routing so `/telegram/*` goes
   only to instance(s) running the bot — the website-only second
   instance must never receive webhook POSTs (no round-robin for
   that path until it also runs the bot).
4. Verify reachability from outside: `GET /healthz` answers
   `200`, and a `POST /telegram/webhook` without the secret
   header answers `403` (in webhook mode) — do this after step 5
   if the endpoint is not mounted yet in polling mode.
5. Set `TELEGRAM_UPDATE_MODE=webhook` and
   `TELEGRAM_WEBHOOK_SECRET` in the server environment, restart
   the bot, check the log line "Telegram webhook endpoint
   mounted", repeat the `403` probe.
6. Register the webhook (final step), from the server or
   anywhere the token/secret env vars are set:
   `python -m services.telegram_webhook register`
   (add `--drop-pending-updates` only if queued updates should
   be discarded).
7. Verify: `python -m services.telegram_webhook info` shows the
   URL with no `last_error_message`, then send the bot a real
   message (`?`) and check the reply.

Rollback: `python -m services.telegram_webhook delete`, set
`TELEGRAM_UPDATE_MODE=polling`, restart. Long polling resumes;
updates queued during the switch are delivered unless dropped.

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
