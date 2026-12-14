"""
Access (authorization) service for the German learning bot.

Given a ``chat_id``, the service returns the chat's plan tier:

- ``free``    — can use all current (free) features
- ``paying``  — can use all free features, plus paying-only features
- ``blocked`` — not allowed to use the bot at all; no feature runs

Implementations:

- :class:`DbAccessService` — tier from the storage backend's user
  row (Oracle ``users.tier``, with lazy expiry via
  ``tier_expires_at``). Used when the Oracle backend is active.
  New/unknown chats are ``free``; registration happens on
  ``/start`` / first contact through the storage service.
- :class:`DefaultAccessService` — every chat is ``free``. Used
  with the Google Sheets rollback backend, preserving the
  original open behaviour.
"""
import logging
from abc import ABC, abstractmethod
from enum import Enum

logger = logging.getLogger(__name__)


class AccessTier(str, Enum):
    """Plan tier of a chat, as returned by the access service."""

    FREE = "free"
    PAYING = "paying"
    BLOCKED = "blocked"


class AccessService(ABC):
    """Interface for deciding what a chat is allowed to do."""

    @abstractmethod
    def get_tier(self, chat_id: int | str) -> AccessTier:
        """Returns the plan tier for ``chat_id``."""

    def is_allowed(self, chat_id: int | str) -> bool:
        """True unless the chat is blocked."""
        return self.get_tier(chat_id) is not AccessTier.BLOCKED

    def is_paying(self, chat_id: int | str) -> bool:
        """True only for chats on the paying plan."""
        return self.get_tier(chat_id) is AccessTier.PAYING

    def can_use_paying_features(self, chat_id: int | str) -> bool:
        """True when the chat may use paying-only features."""
        return self.is_paying(chat_id)


class DefaultAccessService(AccessService):
    """Default policy: every chat is on the free plan.

    No chat is blocked and no chat is paying, so every chat can
    use all current features, and paying-only features answer
    with the plan-upgrade message. This is the policy paired
    with the Google Sheets rollback backend.
    """

    def get_tier(self, chat_id: int | str) -> AccessTier:
        return AccessTier.FREE


class DbAccessService(AccessService):
    """Tier from the storage backend's per-user record.

    The storage service answers ``get_user_tier(chat_id)`` with
    "free" / "paying" / "blocked" (Oracle: users row, paying
    expires lazily at ``tier_expires_at``; unknown chat = free).
    If the database is unreachable the error is logged critically
    and the chat is treated as free: the bot stays usable, paying
    features stay locked, and the misconfiguration is visible in
    the logs instead of silently blocking everyone.
    """

    def __init__(self, storage):
        self._storage = storage

    def get_tier(self, chat_id: int | str) -> AccessTier:
        try:
            tier = str(self._storage.get_user_tier(chat_id)).strip().lower()
        except Exception:
            logger.exception(
                "Could not read tier for chat %s from storage; "
                "treating as free.", chat_id,
            )
            return AccessTier.FREE
        try:
            return AccessTier(tier)
        except ValueError:
            logger.warning(
                "Unknown tier %r for chat %s; treating as free.",
                tier, chat_id,
            )
            return AccessTier.FREE
