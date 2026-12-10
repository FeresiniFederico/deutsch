"""
Access (authorization) service for the German learning bot.

This service decides, for each incoming Telegram message, what the
sending chat is allowed to do. It replaces the allow-list check that
used to be commented out in the message handler.

Given a ``chat_id``, the service returns the chat's plan tier:

- ``free``    — can use all current (free) features
- ``paying``  — can use all free features, plus paying-only features
- ``blocked`` — not allowed to use the bot at all; no feature runs

Today's default implementation, :class:`DefaultAccessService`,
marks **every** chat as ``free``, so behaviour is open like it is
now (with no blocked chats and no paying chats yet). To change the
policy later — for example reading tiers from the storage service,
a database, or a subscription system — implement
:class:`AccessService` in a new class and return it from
``services.create_default_access_service()``; the handlers only
ever talk to this interface.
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

    No chat is blocked and no chat is paying (yet), so every chat
    can use all current features, and paying-only features answer
    with the plan-upgrade message.
    """

    def get_tier(self, chat_id: int | str) -> AccessTier:
        return AccessTier.FREE
