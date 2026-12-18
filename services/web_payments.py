"""
Website payments: Telegram Login (OIDC) + Stripe Checkout.

The bot never mentions payment (Telegram requires digital goods
sold *in* a bot to use Stars; steering bot users to a web
checkout risks the bot being blocked). Selling happens only on
the website, to visitors who arrive there:

1. "Accedi con Telegram" -> OIDC authorization-code flow with
   PKCE against oauth.telegram.org. The verified ID token gives
   the Telegram user id, which in a private chat equals the
   bot's chat_id -- so no token/chat_id ever travels in a URL.
2. The user id is kept in a signed, HttpOnly session cookie
   (stateless: either instance can verify it, no server-side
   session store, multi-instance safe).
3. Plan buttons POST /api/checkout; the server creates a Stripe
   Checkout Session (subscription, CHF) with metadata
   telegram_user_id + plan, and the browser redirects to Stripe.
4. POST /stripe/webhook verifies the Stripe signature, dedupes
   on the Stripe event id (payment_events unique index) and
   writes tier/plan/period-end against that user. Renewals and
   cancellations update the same row via the stored Stripe
   customer/subscription ids.

Everything is standard library only (urllib + hmac + RSA verify
for the RS256 ID token), consistent with services/website.py.

Fail closed: without WEBSITE_BASE_URL, SESSION_SECRET,
TELEGRAM_OIDC_CLIENT_ID/SECRET and STRIPE_SECRET_KEY /
STRIPE_WEBHOOK_SECRET the login/checkout/webhook endpoints
answer 503 with a visible error and nothing is charged or
granted. Configuration steps for Federico are in README.md
("Website payments").
"""
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger("deutsch_bot.web_payments")

PLANS = {
    "low": {"name": "Deutsch Base", "amount_minor": 799, "currency": "chf"},
    "high": {"name": "Deutsch Premium", "amount_minor": 1499, "currency": "chf"},
}

SESSION_COOKIE = "deutsch_session"
_OIDC_COOKIE = "deutsch_oidc"
_SESSION_TTL = 30 * 24 * 3600
_OIDC_TTL = 600
_TELEGRAM_ISSUER = "https://oauth.telegram.org"
_STRIPE_API = "https://api.stripe.com/v1"


class WebPaymentError(RuntimeError):
    """Visible, user-safe failure (status + Italian message)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class WebPaymentsConfig:
    base_url: str = ""
    session_secret: str = ""
    telegram_client_id: str = ""
    telegram_client_secret: str = ""
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_low: str = ""
    stripe_price_high: str = ""

    @classmethod
    def from_settings(cls, settings) -> "WebPaymentsConfig":
        return cls(
            base_url=(settings.website_base_url or "").rstrip("/"),
            session_secret=settings.session_secret or "",
            telegram_client_id=settings.telegram_oidc_client_id or "",
            telegram_client_secret=settings.telegram_oidc_client_secret or "",
            stripe_secret_key=settings.stripe_secret_key or "",
            stripe_webhook_secret=settings.stripe_webhook_secret or "",
            stripe_price_low=settings.stripe_price_low_id or "",
            stripe_price_high=settings.stripe_price_high_id or "",
        )

    @property
    def login_configured(self) -> bool:
        return bool(self.base_url and self.session_secret
                    and self.telegram_client_id
                    and self.telegram_client_secret)

    @property
    def checkout_configured(self) -> bool:
        return bool(self.login_configured and self.stripe_secret_key)

    @property
    def webhook_configured(self) -> bool:
        return bool(self.stripe_webhook_secret)


class WebPayments:
    """Login/session/checkout/webhook logic; transport-agnostic.

    ``storage`` must provide ``ensure_user`` and
    ``apply_subscription_event`` (see services/storage.py).
    ``http_post``/``http_get_json`` are injectable for tests.
    """

    def __init__(self, config: WebPaymentsConfig, storage,
                 http_post=None, http_get_json=None):
        self._cfg = config
        self._storage = storage
        self._http_post = http_post or self._default_http_post
        self._http_get_json = http_get_json or self._default_http_get_json
        self._jwks_cache: tuple[float, dict] | None = None

    @property
    def checkout_configured(self) -> bool:
        return self._cfg.checkout_configured

    # -- signed cookies ------------------------------------------------

    def _sign(self, payload: dict) -> str:
        body = _b64url(json.dumps(payload, separators=(",", ":")).encode())
        sig = hmac.new(self._cfg.session_secret.encode(), body.encode(),
                       hashlib.sha256).digest()
        return f"{body}.{_b64url(sig)}"

    def _unsign(self, value: str | None) -> dict | None:
        if not value or not self._cfg.session_secret:
            return None
        body, _, sig = value.partition(".")
        expected = _b64url(hmac.new(
            self._cfg.session_secret.encode(), body.encode(),
            hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            payload = json.loads(_b64url_decode(body))
        except Exception:
            return None
        if payload.get("exp", 0) < time.time():
            return None
        return payload

    def _cookie(self, name: str, value: str, max_age: int) -> str:
        return (f"{name}={value}; Path=/; Max-Age={max_age}; "
                "HttpOnly; Secure; SameSite=Lax")

    def session_user_id(self, cookies: dict) -> int | None:
        payload = self._unsign(cookies.get(SESSION_COOKIE))
        if not payload:
            return None
        try:
            return int(payload["uid"])
        except (KeyError, TypeError, ValueError):
            return None

    # -- Telegram Login (OIDC + PKCE) ----------------------------------

    def login_redirect(self) -> tuple[str, str]:
        """Returns (authorize_url, Set-Cookie) or raises 503."""
        if not self._cfg.login_configured:
            raise WebPaymentError(
                503, "Accesso non ancora attivo: configurazione mancante.")
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        cookie = self._cookie(_OIDC_COOKIE, self._sign({
            "state": state, "verifier": verifier,
            "exp": int(time.time()) + _OIDC_TTL}), _OIDC_TTL)
        query = urllib.parse.urlencode({
            "client_id": self._cfg.telegram_client_id,
            "redirect_uri": f"{self._cfg.base_url}/auth/telegram/callback",
            "response_type": "code",
            "scope": "openid profile",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return f"{_TELEGRAM_ISSUER}/auth?{query}", cookie

    def login_callback(self, params: dict, cookies: dict) -> str:
        """Exchanges the code, verifies the ID token, returns the
        session Set-Cookie value. Raises WebPaymentError on any
        mismatch -- never logs anyone in on unverified data."""
        if not self._cfg.login_configured:
            raise WebPaymentError(
                503, "Accesso non ancora attivo: configurazione mancante.")
        pending = self._unsign(cookies.get(_OIDC_COOKIE))
        if (not pending or not params.get("code")
                or not hmac.compare_digest(
                    str(params.get("state", "")), str(pending.get("state", "")))):
            raise WebPaymentError(400, "Accesso non valido, riprova.")
        basic = base64.b64encode(
            f"{self._cfg.telegram_client_id}:"
            f"{self._cfg.telegram_client_secret}".encode()).decode()
        try:
            token = self._http_post(
                f"{_TELEGRAM_ISSUER}/token",
                urllib.parse.urlencode({
                    "grant_type": "authorization_code",
                    "code": params["code"],
                    "redirect_uri":
                        f"{self._cfg.base_url}/auth/telegram/callback",
                    "code_verifier": pending["verifier"],
                }).encode(),
                {"Authorization": f"Basic {basic}",
                 "Content-Type": "application/x-www-form-urlencoded"})
        except Exception as exc:
            logger.warning("Telegram token exchange failed: %s", exc)
            raise WebPaymentError(502, "Accesso Telegram non riuscito.")
        claims = self._verify_id_token(token.get("id_token", ""))
        user_id = claims.get("id") or claims.get("sub")
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            raise WebPaymentError(502, "Accesso Telegram non riuscito.")
        # Register now so the webhook can always find the row.
        self._storage.ensure_user(
            user_id,
            username=claims.get("preferred_username"),
            first_name=claims.get("name"))
        return self._cookie(SESSION_COOKIE, self._sign({
            "uid": user_id, "exp": int(time.time()) + _SESSION_TTL}),
            _SESSION_TTL)

    def logout_cookie(self) -> str:
        return self._cookie(SESSION_COOKIE, "", 0)

    def _verify_id_token(self, id_token: str) -> dict:
        try:
            header_b, payload_b, signature_b = id_token.split(".")
            header = json.loads(_b64url_decode(header_b))
            claims = json.loads(_b64url_decode(payload_b))
            signature = _b64url_decode(signature_b)
        except Exception:
            raise WebPaymentError(502, "Accesso Telegram non riuscito.")
        if header.get("alg") != "RS256":
            raise WebPaymentError(502, "Accesso Telegram non riuscito.")
        key = self._jwks_key(header.get("kid", ""))
        if key is None or not self._rsa_verify(
                key, f"{header_b}.{payload_b}".encode(), signature):
            raise WebPaymentError(502, "Accesso Telegram non riuscito.")
        if (claims.get("iss") != _TELEGRAM_ISSUER
                or str(claims.get("aud")) != str(self._cfg.telegram_client_id)
                or claims.get("exp", 0) < time.time()):
            raise WebPaymentError(502, "Accesso Telegram non riuscito.")
        return claims

    def _jwks_key(self, kid: str) -> dict | None:
        now = time.time()
        if self._jwks_cache is None or self._jwks_cache[0] < now:
            try:
                jwks = self._http_get_json(
                    f"{_TELEGRAM_ISSUER}/.well-known/jwks.json")
            except Exception as exc:
                logger.warning("Telegram JWKS fetch failed: %s", exc)
                return None
            self._jwks_cache = (now + 3600, jwks)
        for key in self._jwks_cache[1].get("keys", []):
            if key.get("kid") == kid and key.get("kty") == "RSA":
                return key
        return None

    @staticmethod
    def _rsa_verify(key: dict, message: bytes, signature: bytes) -> bool:
        """RS256 = RSA PKCS#1 v1.5 with SHA-256, stdlib only."""
        try:
            n = int.from_bytes(_b64url_decode(key["n"]), "big")
            e = int.from_bytes(_b64url_decode(key["e"]), "big")
        except Exception:
            return False
        k = (n.bit_length() + 7) // 8
        if len(signature) != k:
            return False
        em = pow(int.from_bytes(signature, "big"), e, n).to_bytes(k, "big")
        digest_info = bytes.fromhex("3031300d060960864801650304020105000420")
        expected = (b"\x00\x01" + b"\xff" * (k - len(digest_info) - 35)
                    + b"\x00" + digest_info
                    + hashlib.sha256(message).digest())
        return hmac.compare_digest(em, expected)

    # -- Stripe Checkout ------------------------------------------------

    def create_checkout(self, user_id: int, plan: str) -> str:
        if plan not in PLANS:
            raise WebPaymentError(400, "Piano non valido.")
        if not self._cfg.checkout_configured:
            raise WebPaymentError(
                503, "Pagamenti non ancora attivi: configurazione mancante.")
        price_id = (self._cfg.stripe_price_low if plan == "low"
                    else self._cfg.stripe_price_high)
        if price_id:
            line_item = {"price": price_id, "quantity": "1"}
        else:
            line_item = {
                "price_data[currency]": PLANS[plan]["currency"],
                "price_data[unit_amount]": str(PLANS[plan]["amount_minor"]),
                "price_data[recurring][interval]": "month",
                "price_data[product_data][name]": PLANS[plan]["name"],
                "quantity": "1",
            }
        form = {
            "mode": "subscription",
            "client_reference_id": str(user_id),
            "metadata[telegram_user_id]": str(user_id),
            "metadata[plan]": plan,
            "subscription_data[metadata][telegram_user_id]": str(user_id),
            "subscription_data[metadata][plan]": plan,
            "success_url": f"{self._cfg.base_url}/?pagamento=ok",
            "cancel_url": f"{self._cfg.base_url}/?pagamento=annullato",
        }
        for key, value in line_item.items():
            form[f"line_items[0][{key}]"] = value
        try:
            session = self._http_post(
                f"{_STRIPE_API}/checkout/sessions",
                urllib.parse.urlencode(form).encode(),
                {"Authorization": f"Bearer {self._cfg.stripe_secret_key}",
                 "Content-Type": "application/x-www-form-urlencoded",
                 "Idempotency-Key":
                     f"checkout-{user_id}-{plan}-{secrets.token_hex(8)}"})
        except Exception as exc:
            logger.warning("Stripe checkout creation failed: %s", exc)
            raise WebPaymentError(502, "Pagamento non disponibile, riprova.")
        url = session.get("url")
        if not url:
            raise WebPaymentError(502, "Pagamento non disponibile, riprova.")
        return url

    # -- Stripe webhook --------------------------------------------------

    def handle_stripe_webhook(self, headers, body: bytes) -> dict:
        if not self._cfg.webhook_configured:
            raise WebPaymentError(503, "Webhook non configurato.")
        signature = headers.get("Stripe-Signature", "") if headers else ""
        if not self._verify_stripe_signature(signature, body):
            raise WebPaymentError(400, "Firma non valida.")
        try:
            event = json.loads(body)
        except Exception:
            raise WebPaymentError(400, "Evento non valido.")
        return self._apply_event(event)

    def _verify_stripe_signature(self, header: str, body: bytes) -> bool:
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        timestamp, given = parts.get("t", ""), parts.get("v1", "")
        if not timestamp or not given:
            return False
        try:
            if abs(time.time() - int(timestamp)) > 300:
                return False
        except ValueError:
            return False
        expected = hmac.new(
            self._cfg.stripe_webhook_secret.encode(),
            timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(given, expected)

    def _apply_event(self, event: dict) -> dict:
        event_type = event.get("type", "")
        obj = (event.get("data") or {}).get("object") or {}
        metadata = obj.get("metadata") or {}
        plan = metadata.get("plan")
        user_id = metadata.get("telegram_user_id") \
            or obj.get("client_reference_id")
        customer_id = obj.get("customer")
        subscription_id = obj.get("subscription") or (
            obj.get("id") if obj.get("object") == "subscription" else None)
        period_end = obj.get("current_period_end") or (
            ((obj.get("lines") or {}).get("data") or [{}])[0]
            .get("period", {}).get("end"))
        amount = obj.get("amount_paid") or obj.get("amount_total")
        currency = (obj.get("currency") or "chf").upper()

        if event_type == "checkout.session.completed":
            status, tier = "active", "paying"
        elif event_type in ("invoice.paid", "invoice.payment_succeeded"):
            status, tier = "active", "paying"
        elif event_type == "invoice.payment_failed":
            status, tier = "past_due", None  # grace: keep tier until expiry
        elif event_type == "customer.subscription.updated":
            stripe_status = obj.get("status", "")
            status = {"active": "active", "trialing": "active",
                      "past_due": "past_due"}.get(stripe_status, "expired")
            tier = "paying" if status == "active" else None
            if obj.get("cancel_at_period_end"):
                status = "cancelled"  # tier stays until period end
                tier = "paying"
        elif event_type == "customer.subscription.deleted":
            status, tier = "expired", "free"
        else:
            return {"received": True, "ignored": event_type}

        if plan not in PLANS:
            plan = next((name for name, spec in PLANS.items()
                         if amount == spec["amount_minor"]), None)
        result = self._storage.apply_subscription_event(
            provider="stripe",
            event_id=str(event.get("id", "")),
            event_type=event_type,
            chat_id=int(user_id) if str(user_id or "").isdigit() else None,
            plan=plan,
            status=status,
            tier=tier,
            external_subscription_id=subscription_id,
            provider_customer_id=customer_id,
            amount_minor=amount,
            currency=currency,
            period_end=(datetime.fromtimestamp(period_end, timezone.utc)
                        if period_end else None),
            payload={"type": event_type},
        )
        return {"received": True, "result": result}

    # -- default HTTP ----------------------------------------------------

    @staticmethod
    def _default_http_post(url: str, body: bytes, headers: dict) -> dict:
        request = urllib.request.Request(url, data=body, headers=headers,
                                         method="POST")
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read())

    @staticmethod
    def _default_http_get_json(url: str) -> dict:
        with urllib.request.urlopen(url, timeout=15) as response:
            return json.loads(response.read())
