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
Z10, streak as JSON in cell E10, and the last daily-exercise run
date in cell F10 — and the behaviour is unchanged. The streak and
last-run date used to live in a local `last_run.json` file; they
are now read and written through the same interface, with the
streak rules kept in `state.py`.

To migrate to a database or another backend:

1. Implement `StorageService` in a new module.
2. Return it from `create_default_storage()` in `services/__init__.py`.

Nothing else needs to change.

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
