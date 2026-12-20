"""Multiple Gemini API keys: parsing + round-robin rotation.

GEN_API_KEY keeps its name/location (.env / Vault value) and may
hold several keys separated by commas. GeminiService keeps the
keys in memory and advances an in-memory counter on every API
call attempt, per process (each instance rotates on its own).
"""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests.stubs import install_stubs

install_stubs()

from config import Settings, parse_api_keys  # noqa: E402
import services.gemini as gemini_module  # noqa: E402
from services.gemini import GeminiService  # noqa: E402


class ParseApiKeysTest(unittest.TestCase):
    def test_single_key_unchanged(self):
        self.assertEqual(parse_api_keys("AIzaSyExample"), ("AIzaSyExample",))

    def test_comma_separated_keys(self):
        self.assertEqual(
            parse_api_keys("key1,key2,key3"),
            ("key1", "key2", "key3"),
        )

    def test_whitespace_and_empty_entries_dropped(self):
        self.assertEqual(
            parse_api_keys(" key1 , ,key2,"),
            ("key1", "key2"),
        )

    def test_empty_value(self):
        self.assertEqual(parse_api_keys(""), ())
        self.assertEqual(parse_api_keys(" , ,"), ())
        self.assertEqual(parse_api_keys(None), ())

    def test_settings_property_parses_gen_api_key(self):
        settings = Settings(gen_api_key="key1,key2")
        self.assertEqual(settings.gen_api_keys, ("key1", "key2"))
        self.assertEqual(Settings(gen_api_key="only").gen_api_keys, ("only",))


class FakeClient:
    """Records which key built it and answers generate_content."""

    instances = []
    failures = {}  # api_key -> list of exceptions to raise first

    def __init__(self, api_key):
        self.api_key = api_key
        self.calls = []
        FakeClient.instances.append(self)
        self.models = SimpleNamespace(
            generate_content=self._generate_content,
        )

    def _generate_content(self, model, contents):
        self.calls.append((model, contents))
        pending = FakeClient.failures.get(self.api_key)
        if pending:
            raise pending.pop(0)
        return SimpleNamespace(text=f"answer via {self.api_key}")


class RoundRobinTest(unittest.TestCase):
    def setUp(self):
        FakeClient.instances = []
        FakeClient.failures = {}
        patcher = patch.object(
            gemini_module.genai, "Client", FakeClient,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_calls_rotate_through_keys_and_wrap(self):
        service = GeminiService(api_keys="key1,key2,key3")
        answers = [service.generate_content("prompt") for _ in range(7)]
        self.assertEqual(
            answers,
            [
                "answer via key1", "answer via key2",
                "answer via key3", "answer via key1",
                "answer via key2", "answer via key3",
                "answer via key1",
            ],
        )
        # One client per key, created lazily and reused.
        self.assertEqual(
            [c.api_key for c in FakeClient.instances],
            ["key1", "key2", "key3"],
        )

    def test_single_key_behaves_as_before(self):
        service = GeminiService(api_keys="only-key")
        for _ in range(3):
            self.assertEqual(
                service.generate_content("prompt"),
                "answer via only-key",
            )
        self.assertEqual(len(FakeClient.instances), 1)

    def test_retry_attempt_uses_next_key(self):
        # First key rate-limited: the retry (same model) must
        # already move on to the next key.
        FakeClient.failures = {"key1": [RuntimeError("429 quota")]}
        service = GeminiService(api_keys=["key1", "key2"])
        with patch.object(gemini_module.time, "sleep", lambda s: None):
            self.assertEqual(
                service.generate_content("prompt"),
                "answer via key2",
            )

    def test_counter_is_thread_safe(self):
        service = GeminiService(api_keys=["key1", "key2", "key3"])
        indexes = []
        lock = threading.Lock()

        def take():
            _, index = service._next_client()
            with lock:
                indexes.append(index)

        threads = [threading.Thread(target=take) for _ in range(30)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # Every slot handed out exactly once per cycle.
        self.assertEqual(
            sorted(indexes), [0] * 10 + [1] * 10 + [2] * 10,
        )

    def test_no_keys_fails_visibly(self):
        service = GeminiService(api_keys="")
        self.assertEqual(service.api_key_count, 0)
        with self.assertRaises(RuntimeError):
            service.generate_content("prompt")


if __name__ == "__main__":
    unittest.main()
