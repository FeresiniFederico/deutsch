"""OCI Vault secret fetch at startup via instance principal.

The bot instance (deutsch-ff) belongs to a dynamic group whose
policy allows reading only the Deutsch secret bundles in the
``deutsch-vault`` vault. At startup the bot fetches the Oracle
database user/password/DSN/wallet-password from Vault using
``InstancePrincipalsSecurityTokenSigner`` — no API key or other
credential is stored on the instance — and keeps the values in
memory only. Secret values are never written to ``.env``, disk,
or logs (log lines name the config keys, never the values, and
exceptions are logged by type only).

Which secret to read for each value is configured with non-secret
environment variables holding the secret OCIDs (identifiers, not
secrets), e.g. ``ORACLE_DB_PASSWORD_SECRET_OCID`` — see
``config.py`` and the README runbook. Any value whose secret OCID
is unset, or whose Vault fetch fails, falls back to the explicit
environment value (``ORACLE_DB_PASSWORD`` etc.), which keeps local
development working without Vault. If neither source provides the
required values, the caller (``services.create_storage``) keeps
its fail-closed behaviour: critical log + StorageConfigError
(process exits; no fallback backend).

The ``oci`` SDK is imported lazily inside
:func:`_create_secrets_client`, so the unit tests never
require it.
"""
import base64
import logging
import os

logger = logging.getLogger(__name__)

# Oracle config keys that may come from Vault, in fetch order.
VAULT_CONFIG_KEYS = ("user", "password", "dsn", "wallet_password")


def _create_secrets_client(signer_factory=None, client_factory=None):
    """Builds an OCI SecretsClient authenticated as the instance.

    ``signer_factory`` / ``client_factory`` are injectable for
    tests; by default the ``oci`` SDK is imported lazily here.
    """
    if signer_factory is None or client_factory is None:
        import oci  # lazy: only Vault mode needs the SDK

        if signer_factory is None:
            signer_factory = (
                oci.auth.signers.InstancePrincipalsSecurityTokenSigner
            )
        if client_factory is None:
            client_factory = oci.secrets.SecretsClient
    signer = signer_factory()
    region = (
        os.getenv("ORACLE_VAULT_REGION", "").strip()
        or getattr(signer, "region", "")
    )
    config = {"region": region} if region else {}
    return client_factory(config, signer=signer)


def _decode_secret_bundle(bundle) -> str:
    """Extracts the UTF-8 value from a get_secret_bundle response."""
    content = bundle.data.secret_bundle_content.content
    # Vault returns secret content base64-encoded.
    value = base64.b64decode(content, validate=True).decode("utf-8")
    return value.rstrip("\r\n")


def fetch_oracle_secrets(secret_ocids, client=None) -> dict:
    """Fetches ``{config_key: value}`` for the given secret OCIDs.

    A failing secret is logged by key and exception type only and
    omitted from the result, so the caller can fall back to the
    environment value for that key; other secrets still load.
    Raises only if the client itself cannot be created.
    """
    wanted = {
        key: str(secret_ocids.get(key) or "").strip()
        for key in VAULT_CONFIG_KEYS
        if str(secret_ocids.get(key) or "").strip()
    }
    if not wanted:
        return {}
    if client is None:
        client = _create_secrets_client()
    fetched = {}
    for key, secret_ocid in wanted.items():
        try:
            bundle = client.get_secret_bundle(secret_ocid)
            value = _decode_secret_bundle(bundle)
        except Exception as exc:  # noqa: BLE001 - fall back to env
            logger.warning(
                "OCI Vault fetch failed for Oracle config %r (%s); "
                "falling back to the environment value if set.",
                key, type(exc).__name__,
            )
            continue
        if value:
            fetched[key] = value
    if fetched:
        logger.info(
            "Loaded Oracle configuration from OCI Vault: %s.",
            ", ".join(sorted(fetched)),
        )
    return fetched


def resolve_oracle_config(base_config, secret_ocids, fetcher=None) -> dict:
    """Overlays Vault values on the environment-derived config.

    ``base_config`` holds the explicit environment values (the
    local-dev fallback); ``secret_ocids`` maps config keys to
    Vault secret OCIDs. Vault wins when it returns a value. If
    Vault is unconfigured or unreachable, the base config is
    returned unchanged — the caller's missing-config handling
    (critical log + StorageConfigError) then applies.
    Secret values are kept in memory only, never logged.
    """
    config = dict(base_config)
    if not any(
        str(secret_ocids.get(key) or "").strip()
        for key in VAULT_CONFIG_KEYS
    ):
        return config
    fetch = fetcher if fetcher is not None else fetch_oracle_secrets
    try:
        fetched = fetch(secret_ocids)
    except Exception as exc:  # noqa: BLE001 - fall back to env
        logger.warning(
            "OCI Vault unavailable (%s); using environment values "
            "for Oracle configuration if set.",
            type(exc).__name__,
        )
        return config
    for key, value in (fetched or {}).items():
        if key in VAULT_CONFIG_KEYS and value:
            config[key] = value
    return config
