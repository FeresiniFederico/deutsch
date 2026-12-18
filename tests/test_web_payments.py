"""Tests for website payments (Telegram Login + Stripe)."""
import hashlib
import hmac
import http.client
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

from services.web_payments import (
    PLANS, WebPaymentError, WebPayments, WebPaymentsConfig,
)
from services.website import start_website_server, stop_website_server


class FakeStorage:
    def __init__(self):
        self.users = {}
        self.events = []

    def ensure_user(self, chat_id, username=None, first_name=None):
        self.users[chat_id] = (username, first_name)
        return True

    def apply_subscription_event(self, **event):
        self.events.append(event)
        return "applied"


def make_payments(storage=None, post=None, get_json=None, **overrides):
    config = WebPaymentsConfig(
        base_url="https://example.ch",
        session_secret="test-secret",
        telegram_client_id="12345",
        telegram_client_secret="client-secret",
        stripe_secret_key="sk_test_x",
        stripe_webhook_secret="whsec_x",
        **overrides,
    )
    return WebPayments(config, storage or FakeStorage(),
                       http_post=post, http_get_json=get_json)


class TestSessionCookie(unittest.TestCase):
    def test_round_trip_and_tamper_rejected(self):
        payments = make_payments()
        cookie = payments._cookie("deutsch_session", payments._sign(
            {"uid": 42, "exp": int(time.time()) + 3600}), 3600)
        value = cookie.split(";")[0].split("=", 1)[1]
        self.assertEqual(
            payments.session_user_id({"deutsch_session": value}), 42)
        tampered = value[:-2] + "aa"
        self.assertIsNone(
            payments.session_user_id({"deutsch_session": tampered}))

    def test_expired_session_rejected(self):
        payments = make_payments()
        value = payments._sign({"uid": 42, "exp": int(time.time()) - 1})
        self.assertIsNone(
            payments.session_user_id({"deutsch_session": value}))


class TestTelegramLogin(unittest.TestCase):
    def test_login_redirect_has_pkce_and_state_cookie(self):
        payments = make_payments()
        url, cookie = payments.login_redirect()
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.assertEqual(query["client_id"], "12345")
        self.assertEqual(query["redirect_uri"],
                         "https://example.ch/auth/telegram/callback")
        self.assertEqual(query["code_challenge_method"], "S256")
        self.assertIn("deutsch_oidc=", cookie)
        self.assertIn("HttpOnly", cookie)

    def test_callback_exchanges_code_and_sets_session(self):
        storage = FakeStorage()
        captured = {}

        def fake_post(url, body, headers):
            captured["url"] = url
            captured["form"] = dict(urllib.parse.parse_qsl(body.decode()))
            captured["headers"] = headers
            return {"id_token": "fake"}

        payments = make_payments(storage, post=fake_post)
        payments._verify_id_token = lambda token: {
            "id": 777, "preferred_username": "fed", "name": "Federico"}
        _url, cookie = payments.login_redirect()
        oidc_value = cookie.split(";")[0].split("=", 1)[1]
        pending = payments._unsign(oidc_value)
        session_cookie = payments.login_callback(
            {"code": "abc", "state": pending["state"]},
            {"deutsch_oidc": oidc_value})
        self.assertEqual(captured["form"]["code"], "abc")
        self.assertEqual(captured["form"]["code_verifier"],
                         pending["verifier"])
        self.assertTrue(captured["headers"]["Authorization"]
                        .startswith("Basic "))
        self.assertEqual(storage.users[777], ("fed", "Federico"))
        value = session_cookie.split(";")[0].split("=", 1)[1]
        self.assertEqual(
            payments.session_user_id({"deutsch_session": value}), 777)

    def test_callback_state_mismatch_rejected(self):
        payments = make_payments()
        _url, cookie = payments.login_redirect()
        oidc_value = cookie.split(";")[0].split("=", 1)[1]
        with self.assertRaises(WebPaymentError):
            payments.login_callback(
                {"code": "abc", "state": "wrong"},
                {"deutsch_oidc": oidc_value})

    def test_unconfigured_login_fails_closed(self):
        payments = WebPayments(WebPaymentsConfig(), FakeStorage())
        with self.assertRaises(WebPaymentError) as ctx:
            payments.login_redirect()
        self.assertEqual(ctx.exception.status, 503)


class TestStripeCheckout(unittest.TestCase):
    def test_checkout_form_carries_user_and_plan(self):
        captured = {}

        def fake_post(url, body, headers):
            captured["form"] = dict(urllib.parse.parse_qsl(body.decode()))
            captured["headers"] = headers
            return {"url": "https://checkout.stripe.com/x"}

        payments = make_payments(post=fake_post)
        url = payments.create_checkout(777, "low")
        self.assertEqual(url, "https://checkout.stripe.com/x")
        form = captured["form"]
        self.assertEqual(form["mode"], "subscription")
        self.assertEqual(form["metadata[telegram_user_id]"], "777")
        self.assertEqual(form["metadata[plan]"], "low")
        self.assertEqual(
            form["subscription_data[metadata][telegram_user_id]"], "777")
        self.assertEqual(
            form["line_items[0][price_data[unit_amount]]"], "799")
        self.assertEqual(
            form["line_items[0][price_data[currency]]"], "chf")
        self.assertIn("Idempotency-Key", captured["headers"])

    def test_high_plan_amount_and_bad_plan(self):
        self.assertEqual(PLANS["high"]["amount_minor"], 1499)
        payments = make_payments(post=lambda *a: {"url": "x"})
        with self.assertRaises(WebPaymentError):
            payments.create_checkout(1, "gold")


class TestStripeWebhook(unittest.TestCase):
    def _signed(self, payments, event):
        body = json.dumps(event).encode()
        timestamp = str(int(time.time()))
        signature = hmac.new(
            b"whsec_x", timestamp.encode() + b"." + body,
            hashlib.sha256).hexdigest()
        return {"Stripe-Signature": f"t={timestamp},v1={signature}"}, body

    def test_checkout_completed_upgrades_user(self):
        storage = FakeStorage()
        payments = make_payments(storage)
        headers, body = self._signed(payments, {
            "id": "evt_1", "type": "checkout.session.completed",
            "data": {"object": {
                "client_reference_id": "777", "customer": "cus_1",
                "subscription": "sub_1", "amount_total": 799,
                "currency": "chf",
                "metadata": {"telegram_user_id": "777", "plan": "low"}}}})
        result = payments.handle_stripe_webhook(headers, body)
        self.assertTrue(result["received"])
        event = storage.events[0]
        self.assertEqual(event["chat_id"], 777)
        self.assertEqual(event["plan"], "low")
        self.assertEqual(event["tier"], "paying")
        self.assertEqual(event["external_subscription_id"], "sub_1")
        self.assertEqual(event["event_id"], "evt_1")

    def test_subscription_deleted_downgrades(self):
        storage = FakeStorage()
        payments = make_payments(storage)
        headers, body = self._signed(payments, {
            "id": "evt_2", "type": "customer.subscription.deleted",
            "data": {"object": {
                "id": "sub_1", "object": "subscription",
                "customer": "cus_1", "metadata": {}}}})
        payments.handle_stripe_webhook(headers, body)
        event = storage.events[0]
        self.assertIsNone(event["chat_id"])  # resolved via sub id in DB
        self.assertEqual(event["tier"], "free")
        self.assertEqual(event["external_subscription_id"], "sub_1")

    def test_bad_signature_rejected(self):
        payments = make_payments()
        with self.assertRaises(WebPaymentError) as ctx:
            payments.handle_stripe_webhook(
                {"Stripe-Signature": "t=1,v1=deadbeef"}, b"{}")
        self.assertEqual(ctx.exception.status, 400)

    def test_unconfigured_webhook_fails_closed(self):
        payments = WebPayments(WebPaymentsConfig(), FakeStorage())
        with self.assertRaises(WebPaymentError) as ctx:
            payments.handle_stripe_webhook({}, b"{}")
        self.assertEqual(ctx.exception.status, 503)


class TestWebsitePaymentEndpoints(unittest.TestCase):
    def setUp(self):
        with tempfile.NamedTemporaryFile(
                "wb", suffix=".html", delete=False) as tmp:
            tmp.write(b"<html>Deutsch</html>")
            self.index_path = tmp.name
        self.addCleanup(os.unlink, self.index_path)
        self.payments = make_payments()
        self.server = start_website_server(
            host="127.0.0.1", port=0, index_path=self.index_path,
            payments=self.payments)
        self.addCleanup(stop_website_server, self.server)
        self.port = self.server.server_address[1]

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_api_me_logged_out(self):
        status, _headers, body = self.request("GET", "/api/me")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertFalse(data["logged_in"])
        self.assertTrue(data["payments_configured"])
        self.assertEqual(data["plans"]["low"]["amount_minor"], 799)

    def test_checkout_requires_login(self):
        status, _headers, body = self.request(
            "POST", "/api/checkout", body=b'{"plan":"low"}',
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 401)
        self.assertIn("Accedi con Telegram", json.loads(body)["error"])

    def test_login_redirects_to_telegram(self):
        status, headers, _body = self.request("GET", "/auth/telegram/login")
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].startswith(
            "https://oauth.telegram.org/auth?"))


if __name__ == "__main__":
    unittest.main()
