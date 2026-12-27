import contextlib
import io
import os
import subprocess
import threading
import time
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import gemini_key

FAKE_KEY = "fake-key-for-tests"
NEW_KEY = "new-key-for-tests"


def _security_result(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(["security"], returncode, stdout, stderr)


class GeminiKeyTests(unittest.TestCase):
    """Every test replaces subprocess.run, so none reaches the real keychain."""

    def setUp(self):
        run_patch = patch("gemini_key.subprocess.run")
        self.mock_run = run_patch.start()
        self.addCleanup(run_patch.stop)

        platform_patch = patch("gemini_key.sys.platform", "darwin")
        platform_patch.start()
        self.addCleanup(platform_patch.stop)

        env_patch = patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("GEMINI_API_KEY", None)
        # What an earlier test read must not answer for this one.
        read_patch = patch("gemini_key._keychain_read", None)
        read_patch.start()
        self.addCleanup(read_patch.stop)

    def _error(self):
        with self.assertRaises(gemini_key.GeminiKeyError) as caught:
            gemini_key.get_gemini_api_key()
        return caught.exception

    def test_environment_variable_wins_over_keychain(self):
        os.environ["GEMINI_API_KEY"] = f" {FAKE_KEY}\n"

        self.assertEqual(gemini_key.get_gemini_api_key(), FAKE_KEY)
        self.mock_run.assert_not_called()

    def test_environment_variable_works_outside_macos(self):
        os.environ["GEMINI_API_KEY"] = FAKE_KEY

        with patch("gemini_key.sys.platform", "linux"):
            self.assertEqual(gemini_key.get_gemini_api_key(), FAKE_KEY)

    def test_blank_environment_variable_falls_back_to_keychain(self):
        os.environ["GEMINI_API_KEY"] = "  "
        self.mock_run.return_value = _security_result(stdout=f"{FAKE_KEY}\n")

        self.assertEqual(gemini_key.get_gemini_api_key(), FAKE_KEY)

    def test_reads_the_item_that_the_readme_registers(self):
        self.mock_run.return_value = _security_result(stdout=f"{FAKE_KEY}\n")

        gemini_key.get_gemini_api_key()

        self.mock_run.assert_called_once()
        args, kwargs = self.mock_run.call_args
        self.assertEqual(
            args[0],
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                "yt-ask",
                "-a",
                "GEMINI_API_KEY",
                "-w",
            ],
        )
        # An inherited stdin would share the MCP server's JSON-RPC stream.
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertGreater(kwargs["timeout"], 0)

    def _get_at_the_same_time(self, result):
        """Call from four threads while macOS is still waiting for the user."""
        together = threading.Barrier(4)

        def read(*args, **kwargs):
            time.sleep(0.2)  # the other three only have to reach the same read
            return result

        def get():
            together.wait(timeout=10)
            return gemini_key.get_gemini_api_key()

        self.mock_run.side_effect = read
        with ThreadPoolExecutor(4) as pool:
            return [pool.submit(get) for _ in range(4)]

    def test_calls_at_the_same_time_ask_macos_once(self):
        calls = self._get_at_the_same_time(_security_result(stdout=f"{FAKE_KEY}\n"))

        self.assertEqual({call.result() for call in calls}, {FAKE_KEY})
        self.assertEqual(gemini_key.get_gemini_api_key(), FAKE_KEY)
        self.mock_run.assert_called_once()

    def test_denying_once_answers_all_calls_at_the_same_time(self):
        calls = self._get_at_the_same_time(_security_result(128))

        for call in calls:
            self.assertIn("refused access", str(call.exception()))
        self.mock_run.assert_called_once()

    def test_a_late_rejection_of_the_old_key_keeps_the_new_one(self):
        self.mock_run.side_effect = [
            _security_result(stdout=f"{FAKE_KEY}\n"),
            _security_result(stdout=f"{NEW_KEY}\n"),
        ]
        gemini_key.get_gemini_api_key()
        gemini_key.forget_gemini_api_key(FAKE_KEY)
        self.assertEqual(gemini_key.get_gemini_api_key(), NEW_KEY)

        gemini_key.forget_gemini_api_key(FAKE_KEY)

        self.assertEqual(gemini_key.get_gemini_api_key(), NEW_KEY)
        self.assertEqual(self.mock_run.call_count, 2)

    def test_asks_again_after_a_failure(self):
        self.mock_run.side_effect = [
            _security_result(128),
            _security_result(stdout=f"{FAKE_KEY}\n"),
        ]

        self._error()

        self.assertEqual(gemini_key.get_gemini_api_key(), FAKE_KEY)

    def test_outside_macos_asks_for_the_environment_variable(self):
        with patch("gemini_key.sys.platform", "linux"):
            error = self._error()

        self.assertIn("set the GEMINI_API_KEY", str(error))
        self.mock_run.assert_not_called()

    def test_failures_say_what_to_do(self):
        cases = {
            "not found": (_security_result(44), "Register it"),
            "locked without a dialog": (_security_result(36), "Unlock"),
            "authorization failed": (_security_result(51), "Unlock"),
            "canceled": (_security_result(128), "allow access"),
            "unknown": (_security_result(7), "exit code 7"),
            "empty": (_security_result(0, "\n"), "Register it again"),
            "timeout": (subprocess.TimeoutExpired("security", 60), "dialog"),
            "cannot run": (FileNotFoundError(), "/usr/bin/security"),
        }

        for name, (outcome, expected) in cases.items():
            with self.subTest(name):
                self.mock_run.side_effect = [outcome]
                self.assertIn(expected, str(self._error()))

    def test_failures_never_expose_the_key(self):
        outcomes = [
            _security_result(code, FAKE_KEY, FAKE_KEY) for code in (7, 36, 44, 51, 128)
        ]
        outcomes.append(_security_result(0, "", FAKE_KEY))
        outcomes.append(
            subprocess.TimeoutExpired("security", 60, output=FAKE_KEY, stderr=FAKE_KEY)
        )

        for outcome in outcomes:
            with self.subTest(outcome=type(outcome).__name__):
                self.mock_run.side_effect = [outcome]
                error = self._error()

                shown = "".join(traceback.format_exception(error))
                self.assertNotIn(FAKE_KEY, shown + str(error) + repr(error))
                # A chained TimeoutExpired would still carry the captured output.
                self.assertIsNone(error.__cause__)
                self.assertIsNone(error.__context__)

    def test_success_prints_and_logs_nothing(self):
        self.mock_run.return_value = _security_result(stdout=f"{FAKE_KEY}\n")
        stdout, stderr = io.StringIO(), io.StringIO()

        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
            self.assertNoLogs(),
        ):
            gemini_key.get_gemini_api_key()

        self.assertEqual(stdout.getvalue() + stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
