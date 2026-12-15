"""
Daily pre-generation orchestration (04:00 job).

At PREGENERATE_TIME (default 04:00 Europe/Zurich) the word of
the day + exercise are generated for every eligible user and
stored through the storage interface (Oracle:
``daily_pregenerated``, one row per chat_id/day); at
MORNING_TIME (default 07:00) the bot sends the stored content
and only generates on the fly for users whose row is missing
or failed. This spreads the Gemini calls over the early
morning instead of bursting them all at 07:00, and a Gemini
outage at 07:00 no longer means nobody gets an exercise.

This module is deliberately transport- and prompt-agnostic:
the caller (bot.py) passes a ``generate_for_user(chat_id)``
callback returning the content to store (a mapping or an
object with ``exercise_text`` / ``pending_context`` / ``word``
/ ``word_message`` attributes), so there is no circular import
between the bot's generation logic and this orchestrator.

Scaling shape:

- Users are walked with keyset pagination
  (``list_eligible_chat_ids(after_chat_id, limit)``), one
  chunk at a time, so memory stays bounded no matter how many
  users register. Blocked users are excluded by storage.
- Within a chunk, generation runs on a small thread pool
  (default 2 workers, hard cap 3 -- each user costs ~3 Gemini
  calls and the free tier is rate-limited per minute, so more
  parallelism mostly buys 429s). Chunks run sequentially.
- Idempotent: a user whose row for today is already ``ready``
  or ``sent`` is skipped without a Gemini call, so re-running
  the job (restart catch-up, manual re-trigger) is safe and
  cheap. A ``failed`` row is retried.
- Failure isolation: one user's failure (Gemini, DB, empty
  context) is logged, recorded via
  ``mark_pregenerated_failed`` and counted; it never stops
  the chunk or the job. The 07:00 send retries those users
  on the fly and notifies them if that fails too, so a 04:00
  failure is never silent end-to-end -- but nobody is woken
  at 04:00 with an error message either.
"""
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Hard cap on parallel Gemini generations, whatever the
# configuration says (free-tier rate limits; see module doc).
MAX_PREGEN_CONCURRENCY = 3


@dataclass
class PregenStats:
    """Outcome counters for one pre-generation run."""

    total: int = 0
    generated: int = 0
    skipped_ready: int = 0
    skipped_sent: int = 0
    failed: int = 0
    chunks: int = 0
    # Set when walking the user list itself failed (DB down,
    # table missing); per-user failures count under `failed`.
    list_error: str | None = None

    def as_dict(self) -> dict:
        return {
            "total": self.total,
            "generated": self.generated,
            "skipped_ready": self.skipped_ready,
            "skipped_sent": self.skipped_sent,
            "failed": self.failed,
            "chunks": self.chunks,
            "list_error": self.list_error,
        }


def iter_user_chunks(storage, chunk_size: int):
    """Yields lists of eligible chat ids, keyset-paginated.

    Each chunk is fetched with ``after_chat_id`` = last id of
    the previous chunk, so the walk is stable while users
    register concurrently and never loads all ids at once.
    A storage error propagates to the caller (the job logs it
    and stops; the 07:00 send is the fallback). A backend
    returning non-ascending ids would loop forever, so that
    raises instead.
    """
    size = max(1, int(chunk_size))
    after = None
    while True:
        chunk = list(storage.list_eligible_chat_ids(
            after_chat_id=after, limit=size,
        ) or [])
        if not chunk:
            return
        if after is not None and chunk[0] <= after:
            raise RuntimeError(
                "list_eligible_chat_ids returned non-ascending "
                f"ids (after={after!r}, chunk starts {chunk[0]!r})"
            )
        yield chunk
        if len(chunk) < size:
            return
        after = chunk[-1]


def _content_field(content, name):
    if isinstance(content, dict):
        return content.get(name)
    return getattr(content, name, None)


def _pregenerate_one(storage, generate_for_user, chat_id, date_str) -> str:
    """Generates+stores one user; returns the outcome name.

    Never raises: every failure is logged, recorded as a
    failed row (best effort) and reported as "failed", so one
    user cannot take down the chunk.
    """
    try:
        existing = storage.get_pregenerated(chat_id, date_str)
        if existing:
            status = str(existing.get("status") or "").strip().lower()
            if status == "sent":
                return "skipped_sent"
            if status == "ready" and str(
                existing.get("exercise_text") or ""
            ).strip():
                return "skipped_ready"
            # failed / ready-but-empty: fall through and retry.

        content = generate_for_user(chat_id)
        exercise_text = _content_field(content, "exercise_text")
        if not exercise_text or not str(exercise_text).strip():
            raise ValueError(
                f"generated exercise for chat {chat_id} is empty"
            )
        storage.save_pregenerated(
            chat_id,
            date_str,
            exercise_text=str(exercise_text),
            pending_context=_content_field(content, "pending_context"),
            word=_content_field(content, "word"),
            word_message=_content_field(content, "word_message"),
        )
        return "generated"
    except Exception as e:
        logger.error(
            "Pre-generation failed for chat %s on %s: %s",
            chat_id, date_str, e,
        )
        try:
            storage.mark_pregenerated_failed(
                chat_id, date_str, error=str(e),
            )
        except Exception as mark_err:
            # e.g. daily_pregenerated table not migrated yet:
            # the 07:00 send falls back to on-the-fly
            # generation, so this must not raise either.
            logger.warning(
                "Could not record pre-generation failure for "
                "chat %s (migration 0007 applied?): %s",
                chat_id, mark_err,
            )
        return "failed"


def pregenerate_all(
    storage,
    generate_for_user,
    date_str: str,
    chunk_size: int = 50,
    concurrency: int = 2,
) -> PregenStats:
    """Pre-generates today's content for every eligible user.

    ``generate_for_user(chat_id)`` returns the content mapping /
    object described in the module docstring and raises on
    failure. Backends without pre-generation support return
    empty stats without touching the callback (Sheets keeps
    its current single-chat morning behaviour).
    """
    stats = PregenStats()
    if getattr(storage, "supports_pregeneration", False) is not True:
        logger.info(
            "Storage backend does not support pre-generation; "
            "skipping the %s pre-generation job.", date_str,
        )
        return stats

    workers = max(1, min(int(concurrency), MAX_PREGEN_CONCURRENCY))
    try:
        for chunk in iter_user_chunks(storage, chunk_size):
            stats.chunks += 1
            stats.total += len(chunk)
            if workers == 1 or len(chunk) == 1:
                outcomes = [
                    _pregenerate_one(
                        storage, generate_for_user, chat_id, date_str,
                    )
                    for chat_id in chunk
                ]
            else:
                outcomes = []
                with ThreadPoolExecutor(
                    max_workers=min(workers, len(chunk)),
                    thread_name_prefix="pregen",
                ) as pool:
                    futures = [
                        pool.submit(
                            _pregenerate_one,
                            storage, generate_for_user, chat_id,
                            date_str,
                        )
                        for chat_id in chunk
                    ]
                    for future in as_completed(futures):
                        # _pregenerate_one never raises.
                        outcomes.append(future.result())
            for outcome in outcomes:
                setattr(stats, outcome, getattr(stats, outcome) + 1)
            logger.info(
                "Pre-generation chunk %d done (%d users): "
                "generated=%d skipped_ready=%d skipped_sent=%d "
                "failed=%d so far.",
                stats.chunks, len(chunk), stats.generated,
                stats.skipped_ready, stats.skipped_sent, stats.failed,
            )
    except Exception as e:
        # Walking the user list failed (DB unreachable, table
        # missing). Users already processed keep their rows;
        # the 07:00 send generates on the fly for the rest.
        stats.list_error = str(e)
        logger.error(
            "Pre-generation for %s stopped while listing users: %s",
            date_str, e,
        )

    logger.info(
        "Pre-generation for %s finished: total=%d generated=%d "
        "skipped_ready=%d skipped_sent=%d failed=%d chunks=%d%s.",
        date_str, stats.total, stats.generated, stats.skipped_ready,
        stats.skipped_sent, stats.failed, stats.chunks,
        f" list_error={stats.list_error!r}" if stats.list_error else "",
    )
    return stats
