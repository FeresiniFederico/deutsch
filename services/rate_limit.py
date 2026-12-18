"""Per-chat token-bucket rate limiting for webhook updates.

Protects against double-taps (duplicate ``traduzione``), stuck
clients and abuse: no legitimate learning flow sends messages
faster than the bucket allows. In-memory per instance on
purpose -- a DB write per message would cost more than what
this protects, and with two instances the effective limit
simply doubles, which is fine for abuse protection. A restart
resets everyone to a full bucket.

Two buckets per chat: messages (burst 5, refill 1 token / 3s)
and inline-button callbacks (burst 20, refill 1 / 0.5s), so
flashcard flipping is never throttled. On limit the update is
silently dropped (logged with the chat_id); replying would
spend Telegram API budget and could itself storm.

Cleanup is opportunistic, no background thread: when a bucket
dict grows past ``max_entries`` and the last sweep was over
``sweep_interval_seconds`` ago, entries idle longer than
``idle_seconds`` are deleted inside ``allow()``. An idle bucket
has refilled to full, and a full bucket is identical to an
absent one, so deletion changes nothing behaviourally.
"""
import logging
import threading
import time
from collections.abc import Callable

logger = logging.getLogger("deutsch_bot.rate_limit")


class TokenBucketLimiter:
    """One token bucket per chat_id, lock-guarded.

    ``clock`` is injectable for tests; production uses
    ``time.monotonic`` so wall-clock jumps cannot refill or
    drain buckets.
    """

    def __init__(
        self,
        burst: float,
        refill_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_entries: int = 10_000,
        idle_seconds: float = 3600.0,
        sweep_interval_seconds: float = 300.0,
    ) -> None:
        self._burst = float(burst)
        self._refill_seconds = float(refill_seconds)
        self._clock = clock
        self._max_entries = max_entries
        self._idle_seconds = idle_seconds
        self._sweep_interval = sweep_interval_seconds
        # chat_id -> (tokens remaining, last refill timestamp)
        self._buckets: dict = {}
        self._last_sweep: float | None = None
        self._lock = threading.Lock()

    def allow(self, chat_id) -> bool:
        """Consume one token for ``chat_id``; False if limited."""
        now = self._clock()
        with self._lock:
            self._maybe_sweep(now)
            tokens, last = self._buckets.get(
                chat_id, (self._burst, now),
            )
            tokens = min(
                self._burst,
                tokens + (now - last) / self._refill_seconds,
            )
            if tokens < 1.0:
                self._buckets[chat_id] = (tokens, now)
                return False
            self._buckets[chat_id] = (tokens - 1.0, now)
            return True

    def _maybe_sweep(self, now: float) -> None:
        """Delete idle buckets; caller holds the lock.

        Only when the dict is oversized and the previous sweep
        is old enough -- a fruitless sweep (everyone active)
        must not rescan on every following request.
        """
        if len(self._buckets) <= self._max_entries:
            return
        if (
            self._last_sweep is not None
            and now - self._last_sweep < self._sweep_interval
        ):
            return
        self._last_sweep = now
        cutoff = now - self._idle_seconds
        stale = [
            chat_id
            for chat_id, (_, last) in self._buckets.items()
            if last < cutoff
        ]
        for chat_id in stale:
            del self._buckets[chat_id]


def _chat_id_of(update: dict):
    """chat_id from a message or callback_query update, or None."""
    if not isinstance(update, dict):
        return None
    message = update.get("message")
    if isinstance(message, dict):
        chat = message.get("chat")
        if isinstance(chat, dict):
            return chat.get("id")
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message")
        if isinstance(message, dict):
            chat = message.get("chat")
            if isinstance(chat, dict):
                return chat.get("id")
    return None


class PerChatRateLimiter:
    """Message + callback buckets, checked per webhook update."""

    def __init__(
        self,
        *,
        burst: float = 5,
        refill_seconds: float = 3.0,
        callback_burst: float = 20,
        callback_refill_seconds: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._messages = TokenBucketLimiter(
            burst, refill_seconds, clock=clock,
        )
        self._callbacks = TokenBucketLimiter(
            callback_burst, callback_refill_seconds, clock=clock,
        )

    def allow_update(self, update: dict) -> bool:
        """False (and a log line) when this chat is over limit.

        Updates without a chat_id pass: the limiter must never
        break a delivery shape it does not understand.
        """
        chat_id = _chat_id_of(update)
        if chat_id is None:
            return True
        is_callback = isinstance(update.get("callback_query"), dict)
        limiter = self._callbacks if is_callback else self._messages
        if limiter.allow(chat_id):
            return True
        logger.info(
            "Rate limit: dropped %s update from chat_id %s.",
            "callback" if is_callback else "message",
            chat_id,
        )
        return False
