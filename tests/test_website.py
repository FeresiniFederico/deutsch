"""
Tests for the landing-page website server (services/website.py).

The bot serves services/website/index.html from its own process at
startup, alongside the Telegram webhook endpoint. A bind failure
must never crash the bot.
"""

import gzip
import http.client
import os
import sys
import tempfile
import unittest

# Make the repository root importable, then install the shared test
# stubs (see tests/stubs.py) before importing any production module.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

from services.website import (
    INDEX_PATH,
    create_website_server,
    start_website_server,
    stop_website_server,
)

INDEX_BODY = b"<!doctype html><title>Deutsch</title>\n"


class WebsiteServerTestCase(unittest.TestCase):
    def setUp(self):
        with tempfile.NamedTemporaryFile(
            "wb", suffix=".html", delete=False
        ) as tmp:
            tmp.write(INDEX_BODY)
            self.index_path = tmp.name
        self.addCleanup(os.unlink, self.index_path)
        self.server = start_website_server(
            host="127.0.0.1", port=0, index_path=self.index_path
        )
        self.assertIsNotNone(self.server)
        self.addCleanup(stop_website_server, self.server)
        self.port = self.server.server_address[1]

    def request(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, headers=headers or {})
            response = conn.getresponse()
            body = response.read()
            return response.status, dict(response.getheaders()), body
        finally:
            conn.close()

    def test_serves_index_at_root(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, INDEX_BODY)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertEqual(int(headers["Content-Length"]), len(INDEX_BODY))

    def test_serves_index_at_index_html_and_ignores_query(self):
        status, _headers, body = self.request("GET", "/index.html?x=1")
        self.assertEqual(status, 200)
        self.assertEqual(body, INDEX_BODY)

    def test_gzip_when_accepted(self):
        status, headers, body = self.request(
            "GET", "/", {"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertEqual(gzip.decompress(body), INDEX_BODY)
        self.assertEqual(int(headers["Content-Length"]), len(body))

    def test_no_gzip_when_refused(self):
        status, headers, body = self.request(
            "GET", "/", {"Accept-Encoding": "gzip;q=0"})
        self.assertEqual(status, 200)
        self.assertNotIn("Content-Encoding", headers)
        self.assertEqual(body, INDEX_BODY)

    def test_etag_304(self):
        _status, headers, _body = self.request("GET", "/")
        status, _headers, body = self.request(
            "GET", "/", {"If-None-Match": headers["ETag"]})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    def test_keep_alive_two_requests_one_connection(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            for _ in range(2):
                conn.request("GET", "/healthz")
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"ok\n")
        finally:
            conn.close()

    def test_listen_backlog_raised(self):
        self.assertEqual(self.server.request_queue_size, 128)

    def test_healthz(self):
        status, headers, body = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"ok\n")
        self.assertIn("text/plain", headers["Content-Type"])

    def test_unknown_path_is_404(self):
        status, _headers, _body = self.request("GET", "/nope")
        self.assertEqual(status, 404)

    def test_head_has_headers_but_no_body(self):
        status, headers, body = self.request("HEAD", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(int(headers["Content-Length"]), len(INDEX_BODY))


class TestWebsiteStartup(unittest.TestCase):
    def test_bind_failure_returns_none_instead_of_raising(self):
        # Occupy a port, then try to start on the same port.
        blocker = create_website_server(host="127.0.0.1", port=0)
        self.addCleanup(blocker.server_close)
        taken_port = blocker.server_address[1]
        with self.assertLogs("deutsch_bot.website", level="ERROR"):
            server = start_website_server(
                host="127.0.0.1", port=taken_port
            )
        self.assertIsNone(server)

    def test_missing_index_returns_none_instead_of_raising(self):
        with self.assertLogs("deutsch_bot.website", level="ERROR"):
            server = start_website_server(
                host="127.0.0.1",
                port=0,
                index_path="/nonexistent/index.html",
            )
        self.assertIsNone(server)

    def test_stop_none_is_a_no_op(self):
        stop_website_server(None)

    def test_bundled_index_exists_and_is_the_landing_page(self):
        body = INDEX_PATH.read_bytes()
        self.assertGreater(len(body), 10_000)
        self.assertIn(b"Deutsch", body)

    def test_landing_opens_simple_and_covers_latest_features(self):
        text = INDEX_PATH.read_text(encoding="utf-8")
        self.assertIn("Impara il tedesco in chat, 5 minuti al giorno", text)
        self.assertIn("Inizia gratis su Telegram", text)
        self.assertIn("spiegazioni in italiano", text)
        self.assertIn("da A1 a B1", text)
        self.assertIn("Gratis in questa fase", text)
        self.assertIn("Nessuna carta richiesta", text)
        self.assertIn("0 CHF", text)
        self.assertIn("7.99 CHF", text)
        self.assertIn("14.99 CHF", text)
        self.assertIn("/auth/telegram/login", text)
        for feature in ("/lezioni", "traduzione", "conversation", "flashcards",
                        "/parola", "/context", "/livello", "/progress",
                        "audio", "word", "streak"):
            self.assertIn(feature, text)
        # No Marco journey, no internal/legacy commands on the site.
        self.assertNotIn("Marco", text)
        self.assertNotIn("test pay", text)
        self.assertNotIn("/logs", text)
        # Self-contained: no external requests; the only external
        # URL is the Telegram deep link on both CTA buttons.
        self.assertNotIn("http://", text)
        self.assertEqual(
            text.count("https://t.me/deutsch_oci_bot?start=website"), 3)
        self.assertEqual(text.count("https://"), 3)


if __name__ == "__main__":
    unittest.main()
