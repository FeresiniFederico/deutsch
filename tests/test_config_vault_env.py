"""Tests for the provisioned vault env file fallback (config.py).

On deutsch-ff the non-secret Oracle/Vault config lives in
/var/lib/ocarun/deutsch-vault.env (path overridable via
DEUTSCH_VAULT_ENV_FILE) and is read as fallback defaults only:
explicit environment/.env values win. A missing file is
ignored. STORAGE_BACKEND is no longer allowlisted (Oracle is
the only backend; a stale line in the file is ignored).
"""
import importlib
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import config

FILE_BODY = """\
# provisioned non-secret config
STORAGE_BACKEND=oracle
ORACLE_WALLET_DIR=/var/lib/ocarun/deutsch-wallet
ORACLE_DB_SCHEMA=ADMIN
ORACLE_DB_USER_SECRET_OCID=ocid1.vaultsecret.example.user
ORACLE_DB_PASSWORD_SECRET_OCID="ocid1.vaultsecret.example.password"
export ORACLE_DB_DSN_SECRET_OCID=ocid1.vaultsecret.example.dsn
ORACLE_WALLET_PASSWORD_SECRET_OCID='ocid1.vaultsecret.example.wallet'
TELEGRAM_TOKEN=must-be-ignored
ORACLE_DB_PASSWORD=must-be-ignored
not a valid line
=$(touch /tmp/should-not-exist)
"""

RELEVANT_ENV = [
    "STORAGE_BACKEND", "ORACLE_WALLET_DIR", "ORACLE_DB_SCHEMA",
    "ORACLE_POOL_MAX", "ORACLE_VAULT_REGION",
    "ORACLE_DB_USER_SECRET_OCID", "ORACLE_DB_PASSWORD_SECRET_OCID",
    "ORACLE_DB_DSN_SECRET_OCID", "ORACLE_WALLET_PASSWORD_SECRET_OCID",
    "DEUTSCH_VAULT_ENV_FILE",
]


class ParseVaultEnvFileTestCase(unittest.TestCase):
    def _write(self, body):
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".env", delete=False)
        handle.write(body)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_parses_allowlisted_keys_only(self):
        values = config._parse_vault_env_file(self._write(FILE_BODY))
        self.assertNotIn("STORAGE_BACKEND", values)
        self.assertEqual(values["ORACLE_WALLET_DIR"],
                         "/var/lib/ocarun/deutsch-wallet")
        self.assertEqual(values["ORACLE_DB_USER_SECRET_OCID"],
                         "ocid1.vaultsecret.example.user")
        # Quotes and export prefix handled, no shell expansion.
        self.assertEqual(values["ORACLE_DB_PASSWORD_SECRET_OCID"],
                         "ocid1.vaultsecret.example.password")
        self.assertEqual(values["ORACLE_DB_DSN_SECRET_OCID"],
                         "ocid1.vaultsecret.example.dsn")
        self.assertEqual(values["ORACLE_WALLET_PASSWORD_SECRET_OCID"],
                         "ocid1.vaultsecret.example.wallet")
        self.assertNotIn("TELEGRAM_TOKEN", values)
        self.assertNotIn("ORACLE_DB_PASSWORD", values)
        self.assertFalse(os.path.exists("/tmp/should-not-exist"))

    def test_missing_file_ignored(self):
        self.assertEqual(
            config._parse_vault_env_file("/nonexistent/deutsch-vault.env"),
            {})


class VaultEnvPrecedenceTestCase(unittest.TestCase):
    def test_file_is_fallback_explicit_env_wins(self):
        defaults = {"ORACLE_WALLET_DIR": "/from/file"}
        with patch.dict(config._VAULT_ENV_DEFAULTS, defaults, clear=True):
            with patch.dict(os.environ, {}, clear=False):
                for key in RELEVANT_ENV:
                    os.environ.pop(key, None)
                self.assertEqual(config._env("ORACLE_WALLET_DIR"),
                                 "/from/file")
                # Explicit value (env or .env via load_dotenv) wins.
                os.environ["ORACLE_WALLET_DIR"] = "/explicit"
                self.assertEqual(config._env("ORACLE_WALLET_DIR"),
                                 "/explicit")
                # Even an explicit empty value wins over the file.
                os.environ["ORACLE_WALLET_DIR"] = ""
                self.assertEqual(config._env("ORACLE_WALLET_DIR"), "")

    def _reload_config(self, env):
        clean = {k: v for k, v in os.environ.items()
                 if k not in RELEVANT_ENV}
        clean.update(env)
        with patch.dict(os.environ, clean, clear=True):
            importlib.reload(config)
            return config.settings

    def tearDown(self):
        # Restore config to the ambient environment for other tests.
        clean = {k: v for k, v in os.environ.items()
                 if k not in RELEVANT_ENV}
        clean["DEUTSCH_VAULT_ENV_FILE"] = "/nonexistent/deutsch-vault.env"
        # Restore the dummy Oracle config tests/stubs.py installs,
        # so later bot imports still pass fail-closed storage.
        clean["ORACLE_WALLET_DIR"] = "/tmp/test-wallet"
        with patch.dict(os.environ, clean, clear=True):
            importlib.reload(config)

    def test_settings_from_file_explicit_env_wins(self):
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".env", delete=False)
        handle.write(FILE_BODY)
        handle.close()
        self.addCleanup(os.unlink, handle.name)

        settings = self._reload_config(
            {"DEUTSCH_VAULT_ENV_FILE": handle.name})
        self.assertFalse(hasattr(settings, "storage_backend"))
        self.assertEqual(settings.oracle_wallet_dir,
                         "/var/lib/ocarun/deutsch-wallet")
        self.assertEqual(settings.oracle_db_schema, "ADMIN")
        self.assertEqual(settings.oracle_db_user_secret_ocid,
                         "ocid1.vaultsecret.example.user")
        self.assertEqual(settings.oracle_wallet_password_secret_ocid,
                         "ocid1.vaultsecret.example.wallet")

        # Explicit environment wins over the provisioned file.
        settings = self._reload_config({
            "DEUTSCH_VAULT_ENV_FILE": handle.name,
            "ORACLE_WALLET_DIR": "/explicit/wallet",
        })
        self.assertEqual(settings.oracle_wallet_dir, "/explicit/wallet")

    def test_missing_file_settings_use_code_defaults(self):
        settings = self._reload_config(
            {"DEUTSCH_VAULT_ENV_FILE": "/nonexistent/deutsch-vault.env"})
        self.assertFalse(hasattr(settings, "storage_backend"))
        self.assertEqual(settings.oracle_wallet_dir, "")
        self.assertEqual(settings.oracle_db_user_secret_ocid, "")


if __name__ == "__main__":
    unittest.main()
