"""
Gemini LLM service with model fallback, timeout control, and retry logic.

Multiple API keys: ``GEN_API_KEY`` (same .env / Vault variable
as before) may hold several keys separated by commas -- see
``config.parse_api_keys``. The keys are kept in memory and used
round-robin: an in-memory counter advances on every API call
attempt (retries and model fallbacks included), so consecutive
calls use consecutive keys, wrapping back to the first. The
counter is per process: each bot instance rotates independently,
which is fine -- no shared state is needed for load spreading.
A single configured key behaves exactly as before.
"""
import time
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from google import genai
from config import parse_api_keys, settings

logger = logging.getLogger(__name__)


class GeminiService:
    def __init__(self, api_keys=None):
        # api_keys: iterable of keys, or one comma-separated
        # string; None reads GEN_API_KEY from settings. The
        # parameter exists for tests -- production passes nothing.
        if api_keys is None:
            api_keys = settings.gen_api_keys
        elif isinstance(api_keys, str):
            api_keys = parse_api_keys(api_keys)
        self._api_keys = tuple(
            key.strip() for key in api_keys if key and key.strip()
        )
        # One lazily-created client per key, kept in memory.
        self._clients = {}
        # Pre-generation calls generate_content from a small
        # thread pool; guard lazy client creation and the
        # round-robin counter so concurrent calls cannot build
        # (and leak) two clients or take the same slot twice.
        self._lock = threading.Lock()
        self._next_index = 0

    @property
    def api_key_count(self) -> int:
        return len(self._api_keys)

    def _next_client(self):
        """Return ``(client, index)`` for the next key in rotation.

        The counter advances on every call, thread-safely.
        ``index`` is 0-based and only ever logged as a position
        (``key 2/3``), never the key itself.
        """
        if not self._api_keys:
            raise RuntimeError(
                "GEN_API_KEY is not configured: set one Gemini "
                "API key, or several separated by commas."
            )
        with self._lock:
            index = self._next_index % len(self._api_keys)
            self._next_index += 1
            key = self._api_keys[index]
            client = self._clients.get(key)
            if client is None:
                logger.info(
                    "Initializing GenAI client for key %d/%d...",
                    index + 1, len(self._api_keys),
                )
                client = genai.Client(api_key=key)
                self._clients[key] = client
        return client, index

    @property
    def client(self):
        """Client for the next key in rotation (legacy accessor)."""
        return self._next_client()[0]

    def generate_content(self, prompt: str) -> str:
        """
        Sends prompt to Gemini trying configured models sequentially.
        Includes per-call timeout and rate-limit backoff. Every
        attempt uses the next API key in round-robin order.
        """
        models = settings.gemini_models
        max_retries = settings.gemini_max_retries_per_model
        timeout = settings.gemini_timeout_seconds

        def _call_api(client, model_name: str, text: str) -> str:
            response = client.models.generate_content(
                model=model_name,
                contents=text,
            )
            return response.text or ""

        for model in models:
            for attempt in range(1, max_retries + 1):
                client, key_index = self._next_client()
                logger.info(
                    "[%s] Attempt %d/%d (timeout: %ds, key %d/%d)...",
                    model, attempt, max_retries, timeout,
                    key_index + 1, len(self._api_keys),
                )
                try:
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        future = executor.submit(
                            _call_api, client, model, prompt,
                        )
                        result = future.result(timeout=timeout)
                        if result:
                            logger.info("[%s] Successfully generated response (%d chars).", model, len(result))
                            return result

                except TimeoutError:
                    logger.warning("[%s] Request timed out after %ds.", model, timeout)
                except Exception as e:
                    err_msg = str(e)
                    logger.warning("[%s] Attempt %d failed: %s", model, attempt, err_msg)
                    if any(code in err_msg for code in ("429", "503", "high demand")):
                        if attempt < max_retries:
                            backoff = attempt * 5
                            logger.info("Rate limit / server load detected. Waiting %ds...", backoff)
                            time.sleep(backoff)
                            continue
                    # Break out to next model if non-retriable error
                    break

        raise RuntimeError("All Gemini model attempts failed or timed out.")
