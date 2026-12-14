"""Tests for OCI Vault secret fetch (services.vault_secrets).

No live OCI: the signer and SecretsClient are fakes. Verifies
that Vault values populate the Oracle config in memory, that a
Vault failure falls back to explicit environment values, that
failure with no environment values keeps the critical-log +
Sheets fallback, and that secret values never reach the logs.
"""
import base64
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from services import create_default_storage
from services.oracle_storage import OracleStorage
from services.sheets import SheetsService
from services.vault_secrets import (
    _create_secrets_client,
    fetch_oracle_secrets,
    resolve_oracle_config,
)

# Sentinel values: distinctive so log assertions can prove the
# real secret never appears in any log line.
VAULT_VALUES = {
    "user": "vault-user-sentinel",
    "password": "vault-password-sentinel",
    "dsn": "vault-dsn-sentinel",
    "wallet_password": "vault-wallet-sentinel",
}
SECRET_OCIDS = {
    "user": "ocid1.vaultsecret.oc1.example.user",
    "password": "ocid1.vaultsecret.oc1.example.password",
    "dsn": "ocid1.vaultsecret.oc1.example.dsn",
    "wallet_password": "ocid1.vaultsecret.oc1.example.wallet",
}
ENV_CONFIG = {
    "user": "env-user",
    "password": "env-password-sentinel",
    "dsn": "env-dsn",
    "wallet_dir": "/tmp/wallet",
    "wallet_password": "env-wallet-sentinel",
    "pool_max": 10,
    "default_chat_id": None,
}


def bundle_for(value):
    return SimpleNamespace(data=SimpleNamespace(
        secret_bundle_content=SimpleNamespace(
            content=base64.b64encode(value.encode()).decode())))


class FakeSecretsClient:
    """Stands in for oci.secrets.SecretsClient."""

    def __init__(self, values_by_ocid, failing_ocids=()):
        self.values_by_ocid = values_by_ocid
        self.failing_ocids = set(failing_ocids)
        self.requested = []

    def get_secret_bundle(self, secret_ocid):
        self.requested.append(secret_ocid)
        if secret_ocid in self.failing_ocids:
            raise RuntimeError("vault unavailable")
        return bundle_for(self.values_by_ocid[secret_ocid])


def fake_client(values=None, failing=()):
    values = VAULT_VALUES if values is None else values
    by_ocid = {SECRET_OCIDS[key]: value for key, value in values.items()}
    return FakeSecretsClient(
        by_ocid, failing_ocids=[SECRET_OCIDS[key] for key in failing])


class TestFetchOracleSecrets(unittest.TestCase):
    def test_success_populates_all_values(self):
        client = fake_client()
        with self.assertLogs("services.vault_secrets", level="INFO") as logs:
            fetched = fetch_oracle_secrets(SECRET_OCIDS, client=client)
        self.assertEqual(fetched, VAULT_VALUES)
        self.assertEqual(sorted(client.requested),
                         sorted(SECRET_OCIDS.values()))
        joined = "\n".join(logs.output)
        for value in VAULT_VALUES.values():
            self.assertNotIn(value, joined)

    def test_unconfigured_ocids_fetch_nothing(self):
        self.assertEqual(fetch_oracle_secrets({}, client=fake_client()), {})
        self.assertEqual(
            fetch_oracle_secrets({"password": "  "}, client=fake_client()),
            {})

    def test_one_failing_secret_omitted_others_load(self):
        client = fake_client(failing=("password",))
        with self.assertLogs("services.vault_secrets", level="WARNING") as logs:
            fetched = fetch_oracle_secrets(SECRET_OCIDS, client=client)
        self.assertNotIn("password", fetched)
        self.assertEqual(fetched["user"], VAULT_VALUES["user"])
        joined = "\n".join(logs.output)
        for value in VAULT_VALUES.values():
            self.assertNotIn(value, joined)


class TestCreateSecretsClient(unittest.TestCase):
    def test_instance_principal_signer_and_region(self):
        signer = SimpleNamespace(region="eu-zurich-1")
        calls = {}

        def client_factory(config, signer=None):
            calls["config"] = config
            calls["signer"] = signer
            return "client"

        client = _create_secrets_client(
            signer_factory=lambda: signer, client_factory=client_factory)
        self.assertEqual(client, "client")
        self.assertIs(calls["signer"], signer)
        self.assertEqual(calls["config"], {"region": "eu-zurich-1"})


class TestResolveOracleConfig(unittest.TestCase):
    def test_vault_values_override_env(self):
        config = resolve_oracle_config(
            dict(ENV_CONFIG), SECRET_OCIDS,
            fetcher=lambda ocids: fetch_oracle_secrets(
                ocids, client=fake_client()))
        for key, value in VAULT_VALUES.items():
            self.assertEqual(config[key], value)
        self.assertEqual(config["wallet_dir"], "/tmp/wallet")

    def test_vault_failure_falls_back_to_env(self):
        def failing_fetcher(ocids):
            raise RuntimeError("no instance principal")

        with self.assertLogs("services.vault_secrets", level="WARNING") as logs:
            config = resolve_oracle_config(
                dict(ENV_CONFIG), SECRET_OCIDS, fetcher=failing_fetcher)
        self.assertEqual(config, ENV_CONFIG)
        joined = "\n".join(logs.output)
        self.assertNotIn(ENV_CONFIG["password"], joined)
        self.assertNotIn(ENV_CONFIG["wallet_password"], joined)

    def test_no_ocids_returns_env_unchanged_without_fetch(self):
        def exploding_fetcher(ocids):  # pragma: no cover - must not run
            raise AssertionError("fetcher called with no OCIDs")

        config = resolve_oracle_config(
            dict(ENV_CONFIG), {}, fetcher=exploding_fetcher)
        self.assertEqual(config, ENV_CONFIG)


def settings_namespace(**overrides):
    values = dict(
        storage_backend="oracle",
        oracle_db_user="",
        oracle_db_password="",
        oracle_db_dsn="",
        oracle_wallet_dir="/tmp/wallet",
        oracle_wallet_password="",
        oracle_pool_max=10,
        telegram_chat_id="",
        oracle_db_user_secret_ocid=SECRET_OCIDS["user"],
        oracle_db_password_secret_ocid=SECRET_OCIDS["password"],
        oracle_db_dsn_secret_ocid=SECRET_OCIDS["dsn"],
        oracle_wallet_password_secret_ocid=SECRET_OCIDS["wallet_password"],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class TestStorageFactoryWithVault(unittest.TestCase):
    def test_vault_success_selects_oracle(self):
        with patch("config.settings", settings_namespace()), \
                patch("services.vault_secrets._create_secrets_client",
                      return_value=fake_client()):
            with self.assertLogs(level="INFO") as logs:
                storage = create_default_storage()
        self.assertIsInstance(storage, OracleStorage)
        joined = "\n".join(logs.output)
        for value in VAULT_VALUES.values():
            self.assertNotIn(value, joined)

    def test_vault_failure_with_env_fallback_selects_oracle(self):
        settings = settings_namespace(
            oracle_db_user=ENV_CONFIG["user"],
            oracle_db_password=ENV_CONFIG["password"],
            oracle_db_dsn=ENV_CONFIG["dsn"],
            oracle_wallet_password=ENV_CONFIG["wallet_password"],
        )
        with patch("config.settings", settings), \
                patch("services.vault_secrets._create_secrets_client",
                      side_effect=RuntimeError("no instance principal")):
            with self.assertLogs(level="WARNING") as logs:
                storage = create_default_storage()
        self.assertIsInstance(storage, OracleStorage)
        joined = "\n".join(logs.output)
        self.assertNotIn(ENV_CONFIG["password"], joined)
        self.assertNotIn(ENV_CONFIG["wallet_password"], joined)

    def test_vault_failure_without_env_falls_back_to_sheets(self):
        with patch("config.settings", settings_namespace()), \
                patch("services.vault_secrets._create_secrets_client",
                      side_effect=RuntimeError("no instance principal")):
            with self.assertLogs(level="WARNING") as logs:
                storage = create_default_storage()
        self.assertIsInstance(storage, SheetsService)
        joined = "\n".join(logs.output)
        self.assertIn("CRITICAL", joined)
        self.assertIn("Falling back to Google Sheets", joined)
        for value in VAULT_VALUES.values():
            self.assertNotIn(value, joined)


if __name__ == "__main__":
    unittest.main()
