"""
Tests for the temporary admin-only /logs command (services/admin_logs.py).

No real journalctl or Telegram call: the subprocess runner and
the bot are mocks.
"""
import io
import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

from services.admin_logs import (  # noqa: E402
    DOCUMENT_THRESHOLD_CHARS,
    LogsError,
    LogsRateLimiter,
    chunk_log_text,
    fetch_logs,
    handle_logs_command,
    parse_logs_command,
    redact_logs,
    send_logs,
    try_handle_admin_update,
)



def admin_role(chat_id):
    return 9999


def user_role(chat_id):
    return 100


def fake_runner(stdout="line one\nline two\n", returncode=0, stderr=""):
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command, returncode, stdout=stdout, stderr=stderr
        )

    runner.calls = calls
    return runner


class ParseTests(unittest.TestCase):
    def test_parse_defaults_and_clamps(self):
        self.assertEqual(parse_logs_command("/logs"), 100)
        self.assertEqual(parse_logs_command("/logs 50"), 50)
        self.assertEqual(parse_logs_command("/logs 5000"), 500)
        self.assertEqual(parse_logs_command("/logs 0"), 1)
        self.assertEqual(parse_logs_command("/logs@deutsch_bot 10"), 10)
        self.assertEqual(parse_logs_command("  /LOGS 25 "), 25)

    def test_non_logs_text_is_not_the_command(self):
        for text in (None, "", "logs", "/logs please", "/logs -5",
                     "/log", "ancora", "/start"):
            self.assertIsNone(parse_logs_command(text), text)

class RedactionTests(unittest.TestCase):
    def test_redacts_known_secret_values(self):
        out = redact_logs(
            "token is abcdefghij and again abcdefghij",
            known_secrets=["abcdefghij"],
        )
        self.assertNotIn("abcdefghij", out)
        self.assertEqual(out.count("[REDACTED]"), 2)

    def test_redacts_telegram_token_and_assignments(self):
        raw = (
            "POST https://api.telegram.org/bot123456789:"
            "AAEabcdefghijklmnopqrstuvwxyz012345/sendMessage\n"
            "ORACLE_DB_PASSWORD=hunter2secret\n"
            "GEN_API_KEY: 'AIzaSyExampleKeyValue123'\n"
            'config {"wallet_password": "walletpw123"}\n'
            "Authorization: Bearer abc.def.ghi\n"
            "dsn oracle://deutsch_app:dbpass123@host:1522/db\n"
        )
        out = redact_logs(raw)
        for leaked in ("AAEabcdefghijklmnopqrstuvwxyz012345",
                       "hunter2secret", "AIzaSyExampleKeyValue123",
                       "walletpw123", "abc.def.ghi", "dbpass123"):
            self.assertNotIn(leaked, out)
        self.assertIn("[REDACTED_TELEGRAM_TOKEN]", out)

    def test_redacts_long_hex_and_tokens_but_keeps_ocids(self):
        ocid = ("ocid1.vaultsecret.oc1.eu-zurich-1."
                "amaaaaaai5d2g3iaiulkwfwz456rwnrcrrgmr4wit4ltdzaotyilhyqxhd2a")
        raw = (
            f"secret ocid {ocid}\n"
            "session 0123456789abcdef0123456789abcdef01234567\n"
            "normal log line about ancora exercise generation\n"
        )
        out = redact_logs(raw)
        self.assertIn(ocid, out)
        self.assertNotIn("0123456789abcdef0123456789abcdef01234567", out)
        self.assertIn("normal log line about ancora", out)


class FetchTests(unittest.TestCase):
    def test_fetch_uses_fixed_argv_no_shell_with_timeout(self):
        runner = fake_runner()
        self.assertEqual(fetch_logs(50, runner=runner),
                         "line one\nline two\n")
        command, kwargs = runner.calls[0]
        self.assertEqual(
            command,
            ["journalctl", "-u", "geminibot", "-n", "50",
             "--no-pager", "-o", "short-iso"],
        )
        self.assertEqual(kwargs["timeout"], 10)
        self.assertNotIn("shell", kwargs)

    def test_fetch_clamps_lines_and_service_name(self):
        runner = fake_runner()
        fetch_logs(99999, service_name="custom", runner=runner)
        command, _ = runner.calls[0]
        self.assertEqual(command[2], "custom")
        self.assertEqual(command[4], "500")

    def test_fetch_failure_raises_logs_error(self):
        runner = fake_runner(returncode=1, stderr="No journal files\n")
        with self.assertRaises(LogsError):
            fetch_logs(10, runner=runner)

    def test_fetch_timeout_and_missing_journalctl(self):
        def timeout_runner(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 10)

        with self.assertRaises(LogsError):
            fetch_logs(10, runner=timeout_runner)

        def missing_runner(command, **kwargs):
            raise FileNotFoundError("journalctl")

        with self.assertRaises(LogsError):
            fetch_logs(10, runner=missing_runner)


class SendTests(unittest.TestCase):
    def test_chunking_respects_limit_and_keeps_lines(self):
        text = "\n".join(f"line {i} " + "x" * 50 for i in range(200))
        chunks = chunk_log_text(text, chunk_chars=500)
        self.assertTrue(all(len(c) <= 500 for c in chunks))
        self.assertEqual("".join(chunks).replace("\n", ""),
                         text.replace("\n", ""))

    def test_send_logs_escapes_html_in_pre_chunks(self):
        bot = MagicMock()
        send_logs(bot, 111, "a < b & c > d\n")
        args, kwargs = bot.send_message.call_args
        self.assertEqual(args[0], 111)
        self.assertIn("<pre>a &lt; b &amp; c &gt; d", args[1])
        self.assertEqual(kwargs["parse_mode"], "HTML")
        bot.send_document.assert_not_called()

    def test_send_logs_long_output_as_document(self):
        bot = MagicMock()
        text = "x" * (DOCUMENT_THRESHOLD_CHARS + 1)
        send_logs(bot, 111, text)
        bot.send_message.assert_not_called()
        args, _kwargs = bot.send_document.call_args
        self.assertEqual(args[0], 111)
        self.assertIsInstance(args[1], io.BytesIO)
        self.assertEqual(args[1].getvalue().decode(), text)


class HandleTests(unittest.TestCase):
    def test_admin_chat_gets_redacted_logs(self):
        for chat_id in (424242, 999, -100123):
            bot = MagicMock()
            runner = fake_runner(
                stdout="hello ORACLE_DB_PASSWORD=pw123456\n"
            )
            handled = handle_logs_command(
                bot, chat_id, "/logs 20", runner=runner,
                rate_limiter=LogsRateLimiter(),
                role_value_provider=admin_role,
            )
            self.assertTrue(handled)
            sent = bot.send_message.call_args[0][1]
            self.assertIn("hello", sent)
            self.assertNotIn("pw123456", sent)

    def test_non_logs_message_not_consumed(self):
        bot = MagicMock()
        self.assertFalse(handle_logs_command(
            bot, 424242, "ancora", runner=fake_runner(),
            rate_limiter=LogsRateLimiter(),
                role_value_provider=admin_role,
        ))
        bot.send_message.assert_not_called()

    def test_journalctl_failure_replies_with_permission_hint(self):
        bot = MagicMock()
        runner = fake_runner(returncode=1, stderr="Permission denied\n")
        handled = handle_logs_command(
            bot, 424242, "/logs", runner=runner,
            rate_limiter=LogsRateLimiter(),
                role_value_provider=admin_role,
        )
        self.assertTrue(handled)
        sent = bot.send_message.call_args[0][1]
        self.assertIn("systemd-journal", sent)

    def test_per_chat_cooldown_throttles_second_call(self):
        bot = MagicMock()
        runner = fake_runner()
        limiter = LogsRateLimiter(cooldown_seconds=10)
        now = [1000.0]
        clock = lambda: now[0]  # noqa: E731
        self.assertTrue(handle_logs_command(
            bot, 111, "/logs", runner=runner,
            rate_limiter=limiter, clock=clock,
            role_value_provider=admin_role,
        ))
        now[0] += 3
        self.assertTrue(handle_logs_command(
            bot, 111, "/logs", runner=runner,
            rate_limiter=limiter, clock=clock,
            role_value_provider=admin_role,
        ))
        # Second call: throttled reply, journalctl not run again.
        self.assertEqual(len(runner.calls), 1)
        sent = bot.send_message.call_args[0][1]
        self.assertIn("riprova tra 7 secondi", sent)
        # A different chat is not cooled down.
        self.assertTrue(handle_logs_command(
            bot, 222, "/logs", runner=runner,
            rate_limiter=limiter, clock=clock,
            role_value_provider=admin_role,
        ))
        self.assertEqual(len(runner.calls), 2)
        # After the cooldown the first chat may call again.
        now[0] += 10
        self.assertTrue(handle_logs_command(
            bot, 111, "/logs", runner=runner,
            rate_limiter=limiter, clock=clock,
            role_value_provider=admin_role,
        ))
        self.assertEqual(len(runner.calls), 3)

    def test_global_concurrency_cap_throttles(self):
        bot = MagicMock()
        runner = fake_runner()
        limiter = LogsRateLimiter(max_concurrent=2)
        self.assertTrue(limiter.acquire(1, now=0.0)[0])
        self.assertTrue(limiter.acquire(2, now=0.0)[0])
        handled = handle_logs_command(
            bot, 3, "/logs", runner=runner,
            rate_limiter=limiter, clock=lambda: 0.0,
            role_value_provider=admin_role,
        )
        self.assertTrue(handled)
        self.assertEqual(runner.calls, [])
        self.assertIn("riprova", bot.send_message.call_args[0][1])
        limiter.release()
        limiter.release()


class AuthorizationTests(unittest.TestCase):
    def test_regular_user_denied_silently(self):
        bot = MagicMock()
        runner = fake_runner()
        handled = handle_logs_command(
            bot, 424242, "/logs", runner=runner,
            rate_limiter=LogsRateLimiter(),
            role_value_provider=user_role,
        )
        self.assertTrue(handled)  # consumed, no fall-through
        bot.send_message.assert_not_called()
        bot.send_document.assert_not_called()
        self.assertEqual(runner.calls, [])

    def test_no_role_provider_denies_fail_closed(self):
        bot = MagicMock()
        runner = fake_runner()
        self.assertTrue(handle_logs_command(
            bot, 424242, "/logs", runner=runner,
            rate_limiter=LogsRateLimiter(),
        ))
        bot.send_message.assert_not_called()
        self.assertEqual(runner.calls, [])

    def test_role_provider_error_denies_fail_closed(self):
        def broken(chat_id):
            raise RuntimeError("DB unreachable")

        bot = MagicMock()
        runner = fake_runner()
        with self.assertLogs("deutsch_bot.admin_logs", level="ERROR"):
            handled = handle_logs_command(
                bot, 424242, "/logs", runner=runner,
                rate_limiter=LogsRateLimiter(),
                role_value_provider=broken,
            )
        self.assertTrue(handled)
        bot.send_message.assert_not_called()
        self.assertEqual(runner.calls, [])

    def test_role_zero_disables_logs(self):
        from services.storage import StorageService

        class NoRoles(StorageService):
            def get_context(self, chat_id=None): return ""
            def read_full_context(self, chat_id=None): return ""
            def update_context(self, text, chat_id=None): pass
            def replace_context(self, text, chat_id=None): pass
            def get_exercise(self, chat_id=None): return ""
            def update_exercise(self, text, chat_id=None): pass
            def get_streak(self, chat_id=None): return (0, 0)
            def update_streak(self, streak, max_streak, chat_id=None): pass
            def get_last_run_date(self, chat_id=None): return None
            def update_last_run_date(self, date_str, chat_id=None): pass
            def get_conversation_status(self, chat_id): return ""
            def set_conversation_status(self, chat_id, status): pass
            def get_conversation_history(self, chat_id): return []
            def set_conversation_history(self, chat_id, messages): pass

        service = NoRoles()
        self.assertEqual(service.get_user_role_value(424242), 0)
        self.assertFalse(service.is_admin(424242))
        bot = MagicMock()
        runner = fake_runner()
        self.assertTrue(handle_logs_command(
            bot, 424242, "/logs", runner=runner,
            rate_limiter=LogsRateLimiter(),
            role_value_provider=service.get_user_role_value,
        ))
        bot.send_message.assert_not_called()
        self.assertEqual(runner.calls, [])


class FastPathTests(unittest.TestCase):
    def update(self, chat_id, text):
        return {
            "update_id": 1,
            "message": {
                "message_id": 2,
                "chat": {"id": chat_id, "type": "private"},
                "text": text,
            },
        }

    def test_logs_from_admin_consumed_before_dispatch(self):
        for chat_id in (424242, 999):
            bot = MagicMock()
            consumed = try_handle_admin_update(
                bot, self.update(chat_id, "/logs 5"),
                runner=fake_runner(),
                rate_limiter=LogsRateLimiter(),
                role_value_provider=admin_role,
            )
            self.assertTrue(consumed)
            bot.send_message.assert_called()

    def test_logs_from_regular_user_consumed_silently(self):
        bot = MagicMock()
        runner = fake_runner()
        consumed = try_handle_admin_update(
            bot, self.update(424242, "/logs 5"),
            runner=runner, rate_limiter=LogsRateLimiter(),
            role_value_provider=user_role,
        )
        self.assertTrue(consumed)
        bot.send_message.assert_not_called()
        self.assertEqual(runner.calls, [])

    def test_normal_message_not_consumed(self):
        bot = MagicMock()
        consumed = try_handle_admin_update(
            bot, self.update(424242, "ancora"),
            runner=fake_runner(), rate_limiter=LogsRateLimiter(),
                role_value_provider=admin_role,
        )
        self.assertFalse(consumed)
        bot.send_message.assert_not_called()

    def test_malformed_updates_not_consumed(self):
        bot = MagicMock()
        for update in ({}, {"message": {}}, {"message": {"chat": {}}},
                       "nope", None):
            self.assertFalse(try_handle_admin_update(
                bot, update, runner=fake_runner(),
                rate_limiter=LogsRateLimiter(),
                role_value_provider=admin_role,
            ))

    def test_logs_not_in_public_help(self):
        from handlers.telegram import format_supported_inputs

        self.assertNotIn("/logs", format_supported_inputs())



if __name__ == "__main__":
    unittest.main()
