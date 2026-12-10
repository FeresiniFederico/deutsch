"""Services package for storage, Gemini LLM, and TTS."""
from services.storage import StorageService
from services.access import AccessService, AccessTier, DefaultAccessService
from services.sheets import SheetsService, GoogleSheetsStorage
from services.gemini import GeminiService
from services.tts import create_audio_buffer

__all__ = [
    "AccessService",
    "AccessTier",
    "DefaultAccessService",
    "create_default_access_service",
    "StorageService",
    "SheetsService",
    "GoogleSheetsStorage",
    "create_default_storage",
    "GeminiService",
    "create_audio_buffer",
]


def create_default_storage() -> StorageService:
    """Returns the default storage backend.

    Today this is Google Sheets. To migrate to another storage
    system, implement ``StorageService`` and return that
    implementation here instead — no other code needs to change.
    """
    return SheetsService()


def create_default_access_service() -> AccessService:
    """Returns the default access (authorization) service.

    Today every chat is on the free plan. To change the policy,
    implement ``AccessService`` and return that implementation
    here instead — no other code needs to change.
    """
    return DefaultAccessService()
