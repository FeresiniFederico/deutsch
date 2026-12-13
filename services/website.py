"""
Landing-page website server.

Serves the static Deutsch landing page
(``services/website/index.html``) from inside the bot process, so every
instance running the bot can also serve the site — the same page
that until now was served separately on the second instance.

Standard library only, no new dependencies. The server runs in a
daemon thread started at bot startup; a failure to bind (for
example the port is already taken) is logged and never crashes
the bot. Disable with ``WEBSITE_ENABLED=false``; the port comes
from ``WEBSITE_PORT`` (default 6767, matching the load-balancer
backend/health-check port used for the website).

The page lives under ``services/`` on purpose: the deploy
workflow copies ``services/`` to the server, so the asset ships
with the code without needing a workflow change.
"""
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

logger = logging.getLogger("deutsch_bot.website")

DEFAULT_PORT = 6767
DEFAULT_HOST = "0.0.0.0"
INDEX_PATH = Path(__file__).resolve().parent / "website" / "index.html"

_HEALTH_BODY = b"ok\n"
_NOT_FOUND_BODY = b"404 Not Found\n"


def _make_handler(index_body: bytes):
    """Builds a request handler serving ``index_body`` at ``/``."""

    class WebsiteHandler(BaseHTTPRequestHandler):
        def _serve(self, send_body: bool) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                body = index_body
                content_type = "text/html; charset=utf-8"
                cache_control = "public, max-age=300"
                status = 200
            elif path == "/healthz":
                body = _HEALTH_BODY
                content_type = "text/plain; charset=utf-8"
                cache_control = "no-store"
                status = 200
            else:
                body = _NOT_FOUND_BODY
                content_type = "text/plain; charset=utf-8"
                cache_control = "no-store"
                status = 404
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            if send_body:
                self.wfile.write(body)

        def do_GET(self) -> None:
            self._serve(True)

        def do_HEAD(self) -> None:
            self._serve(False)

        def log_message(self, format, *args) -> None:
            logger.debug("%s - %s", self.address_string(), format % args)

    return WebsiteHandler


def create_website_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    index_path: str | os.PathLike | None = None,
) -> ThreadingHTTPServer:
    """Creates (but does not start) the website HTTP server.

    Raises ``OSError`` if the address cannot be bound or the index
    file cannot be read; callers that must not crash should use
    :func:`start_website_server` instead.
    """
    path = Path(index_path) if index_path is not None else INDEX_PATH
    index_body = path.read_bytes()
    server = ThreadingHTTPServer((host, port), _make_handler(index_body))
    server.daemon_threads = True
    return server


def start_website_server(
    enabled: bool = True,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    index_path: str | os.PathLike | None = None,
) -> ThreadingHTTPServer | None:
    """Starts the website server in a daemon thread.

    Returns the running server, or ``None`` when disabled or when
    startup fails. A bind/read failure is logged clearly and never
    propagates: the bot must keep running without the website.
    """
    if not enabled:
        logger.info("Website server disabled (WEBSITE_ENABLED=false).")
        return None
    try:
        server = create_website_server(host=host, port=port, index_path=index_path)
    except OSError as exc:
        logger.error(
            "Website server failed to start on %s:%s (%s); "
            "continuing without the website.",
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
    return server


def stop_website_server(server: ThreadingHTTPServer | None) -> None:
    """Stops a server returned by :func:`start_website_server`."""
    if server is None:
        return
    server.shutdown()
    server.server_close()
