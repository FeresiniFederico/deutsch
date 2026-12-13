"""
Tests for Telegram webhook support (services/telegram_webhook.py
and its mounting in services/website.py).

No real Telegram API call is made: registration helpers are tested
with an injected fake HTTP function, and dispatch with a mock.
"""
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from tests.stubs import install_stubs

install_stubs()

from services.telegram_webhook import (  # noqa: E402
    DEFAULT_WEBHOOK_URL,
    SECRET_HEADER,
    DuplicateUpdateGuard,
    TelegramWebhook,
    build_set_webhook_payload,
    delete_webhook,
    get_webhook_info,
    register_webhook,
    resolve_update_mode,
)
from services.website import create_website_server  # noqa: E402

SECRET = "test-secret_123"
SAMPLE_UPDATE = {
    "update_id": 424242,
    "message": {
        "message_id": 7,
        "date": 1797180000,
        "chat": {"id": 111, "type": "private"},
        "from": {"id": 111, "is_bot": False, "first_name": "Test"},
        "text": "ancora",
    },
}


def make_webhook(secret=SECRET):
    dispatch = MagicMock()
    return TelegramWebhook(secret=secret, dispatch=dispatch), dispatch


class WebhookEndpointLogicTests(unittest.TestCase):
    def test_valid_delivery_dispatches_update(self):
        webhook, dispatch = make_webhook()
        status, body = webhook.handle(
            {SECRET_HEADER: SECRET}, json.dumps(SAMPLE_UPDATE).encode()
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})
        dispatch.assert_called_once_with(SAMPLE_UPDATE)

    def test_wrong_secret_rejected(self):
        webhook, dispatch = make_webhook()
        status, _ = webhook.handle(
            {SECRET_HEADER: "wrong"}, json.dumps(SAMPLE_UPDATE).encode()
        )
        self.assertEqual(status, 403)
        dispatch.assert_not_called()

    def test_missing_secret_rejected(self):
        webhook, dispatch = make_webhook()
        status, _ = webhook.handle({}, json.dumps(SAMPLE_UPDATE).encode())
        self.assertEqual(status, 403)
        dispatch.assert_not_called()

    def test_unconfigured_secret_fails_closed(self):
        webhook, dispatch = make_webhook(secret="")
        status, _ = webhook.handle(
            {SECRET_HEADER: ""}, json.dumps(SAMPLE_UPDATE).encode()
        )
        self.assertEqual(status, 503)
        dispatch.assert_not_called()

    def test_malformed_json_rejected_without_dispatch(self):
        webhook, dispatch = make_webhook()
        status, _ = webhook.handle({SECRET_HEADER: SECRET}, b"not json{")
        self.assertEqual(status, 400)
        dispatch.assert_not_called()

    def test_non_object_json_rejected(self):
        webhook, dispatch = make_webhook()
        status, _ = webhook.handle({SECRET_HEADER: SECRET}, b"[1, 2]")
        self.assertEqual(status, 400)
        dispatch.assert_not_called()

    def test_duplicate_update_id_dispatched_once(self):
        webhook, dispatch = make_webhook()
        body = json.dumps(SAMPLE_UPDATE).encode()
        first, _ = webhook.handle({SECRET_HEADER: SECRET}, body)
        second, second_body = webhook.handle({SECRET_HEADER: SECRET}, body)
        self.assertEqual((first, second), (200, 200))
        self.assertTrue(json.loads(second_body)["duplicate"])
        dispatch.assert_called_once()

    def test_dispatch_failure_still_answers_200(self):
        dispatch = MagicMock(side_effect=RuntimeError("boom"))
        webhook = TelegramWebhook(secret=SECRET, dispatch=dispatch)
        with self.assertLogs("deutsch_bot.telegram_webhook", level="ERROR"):
            status, _ = webhook.handle(
                {SECRET_HEADER: SECRET}, json.dumps(SAMPLE_UPDATE).encode()
            )
        self.assertEqual(status, 200)


class DuplicateGuardTests(unittest.TestCase):
    def test_guard_evicts_oldest(self):
        guard = DuplicateUpdateGuard(max_size=2)
        self.assertFalse(guard.is_duplicate(1))
        self.assertFalse(guard.is_duplicate(2))
        self.assertTrue(guard.is_duplicate(1))
        self.assertFalse(guard.is_duplicate(3))  # evicts 1
        self.assertFalse(guard.is_duplicate(1))


class ModeSelectionTests(unittest.TestCase):
    def test_default_and_polling(self):
        self.assertEqual(resolve_update_mode("polling", ""), "polling")
        self.assertEqual(resolve_update_mode("", ""), "polling")

    def test_webhook_requires_secret(self):
        self.assertEqual(resolve_update_mode("webhook", SECRET), "webhook")
        with self.assertLogs("deutsch_bot.telegram_webhook", level="ERROR"):
            self.assertEqual(resolve_update_mode("webhook", ""), "polling")

    def test_unknown_mode_falls_back_to_polling(self):
        with self.assertLogs("deutsch_bot.telegram_webhook", level="ERROR"):
            self.assertEqual(resolve_update_mode("carrier-pigeon", SECRET), "polling")


class RegistrationHelperTests(unittest.TestCase):
    def test_payload_shape(self):
        payload = build_set_webhook_payload(secret=SECRET)
        self.assertEqual(payload["url"], DEFAULT_WEBHOOK_URL)
        self.assertEqual(payload["secret_token"], SECRET)
        self.assertEqual(payload["allowed_updates"], ["message"])
        self.assertFalse(payload["drop_pending_updates"])

    def test_payload_rejects_bad_secret_and_http_url(self):
        with self.assertRaises(ValueError):
            build_set_webhook_payload(secret="bad secret!")
        with self.assertRaises(ValueError):
            build_set_webhook_payload(
                url="http://example.com/telegram/webhook", secret=SECRET
            )

    def test_register_uses_injected_http(self):
        calls = []

        def fake_post(url, payload):
            calls.append((url, payload))
            return {"ok": True, "result": True}

        result = register_webhook(
            "123:token", SECRET, drop_pending_updates=True, http_post=fake_post
        )
        self.assertTrue(result["ok"])
        url, payload = calls[0]
        self.assertEqual(url, "https://api.telegram.org/bot123:token/setWebhook")
        self.assertEqual(payload["secret_token"], SECRET)
        self.assertTrue(payload["drop_pending_updates"])

    def test_register_requires_token_and_secret(self):
        with self.assertRaises(ValueError):
            register_webhook("", SECRET, http_post=MagicMock())
        with self.assertRaises(ValueError):
            register_webhook("123:token", "", http_post=MagicMock())

    def test_delete_and_info_use_injected_http(self):
        post_calls, get_calls = [], []

        delete_webhook(
            "123:token",
            http_post=lambda url, payload: post_calls.append((url, payload))
            or {"ok": True},
        )
        get_webhook_info(
            "123:token",
            http_get=lambda url: get_calls.append(url) or {"ok": True},
        )
        self.assertTrue(post_calls[0][0].endswith("/deleteWebhook"))
        self.assertEqual(post_calls[0][1], {"drop_pending_updates": False})
        self.assertTrue(get_calls[0].endswith("/getWebhookInfo"))


class WebhookHttpMountingTests(unittest.TestCase):
    """The endpoint mounted on the website server (same port)."""

    def setUp(self):
        self.dispatch = MagicMock()
        webhook = TelegramWebhook(secret=SECRET, dispatch=self.dispatch)
        tmp = tempfile.NamedTemporaryFile(
            "wb", suffix=".html", delete=False
        )
        tmp.write(b"<html>landing</html>")
        tmp.close()
        self.addCleanup(Path(tmp.name).unlink, missing_ok=True)
        self.server = create_website_server(
            host="127.0.0.1", port=0, index_path=tmp.name, webhook=webhook
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, data

    def test_post_webhook_over_http(self):
        status, _ = self.request(
            "POST",
            "/telegram/webhook",
            body=json.dumps(SAMPLE_UPDATE).encode(),
            headers={SECRET_HEADER: SECRET, "Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.dispatch.assert_called_once_with(SAMPLE_UPDATE)

    def test_post_webhook_wrong_secret_over_http(self):
        status, _ = self.request(
            "POST",
            "/telegram/webhook",
            body=json.dumps(SAMPLE_UPDATE).encode(),
            headers={SECRET_HEADER: "nope"},
        )
        self.assertEqual(status, 403)
        self.dispatch.assert_not_called()

    def test_get_webhook_path_is_405_and_site_still_served(self):
        status, _ = self.request("GET", "/telegram/webhook")
        self.assertEqual(status, 405)
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"landing", body)
        status, _ = self.request("GET", "/healthz")
        self.assertEqual(status, 200)

    def test_post_unknown_path_is_404(self):
        status, _ = self.request("POST", "/nope", body=b"{}")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
