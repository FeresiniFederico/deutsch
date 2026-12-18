"""
Keyset-paginated user chunking for the morning send.

The 04:00 pre-generation job that used to live here is gone
(2026-12-15): each user's next exercise is generated
asynchronously after they reply to the current one (or
consume one) and stored in ``next_exercise`` (migration
0010), so the 07:00 send and manual "traduzione" serve it
instantly, with synchronous generation as fallback. See
``ensure_next_exercise_async`` in bot.py.

What remains is the chunk walker the morning fan-out uses:
users are walked with keyset pagination
(``list_eligible_chat_ids(after_chat_id, limit)``), one
chunk at a time, so memory stays bounded no matter how many
users register. Blocked users are excluded by storage.
"""
import logging

logger = logging.getLogger(__name__)


def iter_user_chunks(storage, chunk_size: int):
    """Yields lists of eligible chat ids, keyset-paginated.

    Each chunk is fetched with ``after_chat_id`` = last id of
    the previous chunk, so the walk is stable while users
    register concurrently and never loads all ids at once.
    A storage error propagates to the caller. A backend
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
