"""
Landing-page website server.

Serves the static Deutsch landing page
(``services/website/index.html``) from inside the bot process, so every
instance running the bot can also serve the site — the same page
that until now was served separately on the second instance.

Standard library only, no new dependencies. The server runs in a
daemon thread started at bot startup and always runs — it also
carries the Telegram webhook, the bot's only update-delivery
mechanism. A failure to bind (for example the port is already
taken) is logged critically and never crashes the bot: the
scheduler keeps running and Telegram retries deliveries. The
port comes from ``WEBSITE_PORT`` (default 6767, matching the
load-balancer backend/health-check port).

The page lives under ``services/`` on purpose: the deploy
workflow copies ``services/`` to the server, so the asset ships
with the code without needing a workflow change.

The same server mounts ``POST /telegram/webhook`` (see
``services/telegram_webhook.py``) on this port, so the load
balancer's 443 -> 6767 routing carries both the site and
Telegram updates and port 8080 stays free for certificate
renewal.

The page is pre-compressed with gzip at startup and served
with an ETag; the server uses HTTP/1.1 keep-alive and a listen
backlog of 128 (see the 2026-12-14 stress-test report).
"""
import gzip
import hashlib
import json
import logging
import os
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from services.telegram_webhook import WEBHOOK_PATH, TelegramWebhook
from services.web_payments import PLANS, WebPaymentError

logger = logging.getLogger("deutsch_bot.website")

DEFAULT_PORT = 6767
DEFAULT_HOST = "0.0.0.0"
INDEX_PATH = Path(__file__).resolve().parent / "website" / "index.html"

_HEALTH_BODY = b"ok\n"
_NOT_FOUND_BODY = b"404 Not Found\n"
_METHOD_NOT_ALLOWED_BODY = b"405 Method Not Allowed\n"
_TOO_LARGE_BODY = b'{"ok":false}'
# Telegram updates are small JSON objects; refuse anything huge.
_MAX_WEBHOOK_BODY = 1_000_000


class _WebsiteHTTPServer(ThreadingHTTPServer):
    # socketserver's default listen backlog is 5, which the
    # 2026-12-14 stress test showed collapsing into queueing at
    # ~50 concurrent connections. 128 absorbs bursts; handler
    # threads remain daemon threads.
    request_queue_size = 128


def _accepts_gzip(header: str | None) -> bool:
    """True if an Accept-Encoding header allows gzip (q != 0)."""
    if not header:
        return False
    for part in header.split(","):
        coding, _, params = part.strip().partition(";")
        if coding.strip().lower() in ("gzip", "*"):
            return "q=0" not in params.replace(" ", "")
    return False


def _make_handler(index_body: bytes, webhook: TelegramWebhook | None = None,
                  payments=None):
    """Builds a request handler serving ``index_body`` at ``/``.

    ``POST /telegram/webhook`` is handed to ``webhook`` (the bot
    always passes one; ``None`` exists only for unit tests of the
    plain website, where the path is a plain 404).
    """

    # Compress once at startup: the ~50 KB page becomes ~15 KB,
    # which triples page throughput through the 10 Mbps load
    # balancer (stress test, 2026-12-14).
    index_gzip_body = gzip.compress(index_body, compresslevel=9, mtime=0)
    index_etag = '"' + hashlib.sha256(index_body).hexdigest()[:32] + '"'

    class WebsiteHandler(BaseHTTPRequestHandler):
        # HTTP/1.1 keep-alive avoids a fresh TCP/TLS connection per
        # request; every response carries Content-Length, so this
        # is safe. The timeout stops idle/slow clients holding a
        # handler thread forever.
        protocol_version = "HTTP/1.1"
        timeout = 10

        def _respond(self, status: int, body: bytes, content_type: str,
                     cache_control: str, send_body: bool = True,
                     extra_headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if send_body:
                self.wfile.write(body)

        def _cookies(self) -> dict:
            cookies = {}
            for part in (self.headers.get("Cookie") or "").split(";"):
                name, _, value = part.strip().partition("=")
                if name:
                    cookies[name] = value
            return cookies

        def _json(self, status: int, payload: dict,
                  extra_headers: dict | None = None) -> None:
            self._respond(status, json.dumps(payload).encode(),
                          "application/json", "no-store",
                          extra_headers=extra_headers)

        def _redirect(self, location: str,
                      extra_headers: dict | None = None) -> None:
            self._respond(302, b"", "text/html; charset=utf-8",
                          "no-store", send_body=False,
                          extra_headers={"Location": location,
                                         **(extra_headers or {})})

        def _payments_unavailable(self) -> None:
            self._json(503, {"ok": False, "error":
                             "Pagamenti non ancora attivi."})

        def _serve(self, send_body: bool) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/auth/telegram/login":
                if payments is None:
                    self._payments_unavailable()
                    return
                try:
                    url, cookie = payments.login_redirect()
                except WebPaymentError as exc:
                    self._json(exc.status, {"ok": False, "error": exc.message})
                    return
                self._redirect(url, {"Set-Cookie": cookie})
                return
            elif path == "/auth/telegram/callback":
                if payments is None:
                    self._payments_unavailable()
                    return
                params = dict(urllib.parse.parse_qsl(
                    urllib.parse.urlsplit(self.path).query))
                try:
                    cookie = payments.login_callback(params, self._cookies())
                except WebPaymentError as exc:
                    self._json(exc.status, {"ok": False, "error": exc.message})
                    return
                self._redirect("/#prezzi", {"Set-Cookie": cookie})
                return
            elif path == "/auth/logout":
                cookie = payments.logout_cookie() if payments else ""
                self._redirect("/", {"Set-Cookie": cookie} if cookie else None)
                return
            elif path == "/api/me":
                user_id = (payments.session_user_id(self._cookies())
                           if payments else None)
                self._json(200, {
                    "ok": True,
                    "logged_in": user_id is not None,
                    "payments_configured": bool(
                        payments and payments.checkout_configured),
                    "plans": {name: {"amount_minor": spec["amount_minor"],
                                     "currency": spec["currency"]}
                              for name, spec in PLANS.items()},
                })
                return
            if path in ("/", "/index.html"):
                if self.headers.get("If-None-Match") == index_etag:
                    self._respond(304, b"", "text/html; charset=utf-8",
                                  "public, max-age=300", send_body=False,
                                  extra_headers={"ETag": index_etag,
                                                 "Vary": "Accept-Encoding"})
                    return
                gzipped = _accepts_gzip(self.headers.get("Accept-Encoding"))
                body = index_gzip_body if gzipped else index_body
                content_type = "text/html; charset=utf-8"
                cache_control = "public, max-age=300"
                status = 200
                extra = {"ETag": index_etag, "Vary": "Accept-Encoding"}
                if gzipped:
                    extra["Content-Encoding"] = "gzip"
                self._respond(status, body, content_type, cache_control,
                              send_body, extra_headers=extra)
                return
            elif path == "/healthz":
                body = _HEALTH_BODY
                content_type = "text/plain; charset=utf-8"
                cache_control = "no-store"
                status = 200
            elif path == WEBHOOK_PATH and webhook is not None:
                body = _METHOD_NOT_ALLOWED_BODY
                content_type = "text/plain; charset=utf-8"
                cache_control = "no-store"
                status = 405
            else:
                body = _NOT_FOUND_BODY
                content_type = "text/plain; charset=utf-8"
                cache_control = "no-store"
                status = 404
            self._respond(status, body, content_type, cache_control, send_body)

        def do_GET(self) -> None:
            self._serve(True)

        def do_HEAD(self) -> None:
            self._serve(False)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/api/checkout", "/stripe/webhook"):
                if payments is None:
                    self._payments_unavailable()
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length > _MAX_WEBHOOK_BODY:
                    self._respond(413, _TOO_LARGE_BODY,
                                  "application/json", "no-store")
                    return
                body = self.rfile.read(length) if length > 0 else b""
                try:
                    if path == "/stripe/webhook":
                        result = payments.handle_stripe_webhook(
                            self.headers, body)
                        self._json(200, result)
                    else:
                        user_id = payments.session_user_id(self._cookies())
                        if user_id is None:
                            raise WebPaymentError(
                                401, "Accedi con Telegram prima di pagare.")
                        plan = (json.loads(body or b"{}") or {}).get("plan")
                        url = payments.create_checkout(user_id, plan)
                        self._json(200, {"ok": True, "url": url})
                except WebPaymentError as exc:
                    self._json(exc.status,
                               {"ok": False, "error": exc.message})
                except Exception:
                    logger.exception("Website payment endpoint failed")
                    self._json(500, {"ok": False, "error":
                                     "Errore interno, riprova."})
                return
            if path != WEBHOOK_PATH or webhook is None:
                self._respond(404, _NOT_FOUND_BODY,
                              "text/plain; charset=utf-8", "no-store")
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > _MAX_WEBHOOK_BODY:
                self._respond(413, _TOO_LARGE_BODY,
                              "application/json", "no-store")
                return
            body = self.rfile.read(length) if length > 0 else b""
            status, response_body = webhook.handle(self.headers, body)
            self._respond(status, response_body,
                          "application/json", "no-store")

        def log_message(self, format, *args) -> None:
            logger.debug("%s - %s", self.address_string(), format % args)

    return WebsiteHandler


def create_website_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    index_path: str | os.PathLike | None = None,
    webhook: TelegramWebhook | None = None,
    payments=None,
) -> ThreadingHTTPServer:
    """Creates (but does not start) the website HTTP server.

    Raises ``OSError`` if the address cannot be bound or the index
    file cannot be read; callers that must not crash should use
    :func:`start_website_server` instead.
    """
    path = Path(index_path) if index_path is not None else INDEX_PATH
    index_body = path.read_bytes()
    server = _WebsiteHTTPServer(
        (host, port), _make_handler(index_body, webhook, payments))
    server.daemon_threads = True
    return server


def start_website_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    index_path: str | os.PathLike | None = None,
    webhook: TelegramWebhook | None = None,
    payments=None,
) -> ThreadingHTTPServer | None:
    """Starts the website server in a daemon thread.

    Returns the running server, or ``None`` when startup fails.
    A bind/read failure is logged clearly and never propagates:
    the bot process (and its scheduler) must keep running; the
    caller logs critically that no updates can arrive.
    """
    try:
        server = create_website_server(
            host=host, port=port, index_path=index_path, webhook=webhook,
            payments=payments,
        )
    except OSError as exc:
        logger.error(
            "Website/webhook server failed to start on %s:%s (%s).",
            host,
            port,
            exc,
        )
        return None
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.5},
        name="website-server",
        daemon=True,
    )
    thread.start()
    bound_host, bound_port = server.server_address[:2]
    logger.info("Website server listening on http://%s:%s/", bound_host, bound_port)
    if webhook is not None:
        logger.info("Telegram webhook endpoint mounted at POST %s", WEBHOOK_PATH)
    return server


def stop_website_server(server: ThreadingHTTPServer | None) -> None:
    """Stops a server returned by :func:`start_website_server`."""
    if server is None:
        return
    server.shutdown()
    server.server_close()
