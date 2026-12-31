import asyncio
import contextlib
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx2

import gemini_ask
import server

VIDEO_ID = "aircAruvnKk"
FAKE_KEY = "fake-key-for-tests"
# What the fake Gemini does with a request: a status code and body, or an error.
Outcome = tuple[int, dict] | Exception
ROOT = Path(__file__).resolve().parent.parent
HTTP_LOG = logging.getLogger("httpx2")
HTTP_LOG.setLevel(logging.WARNING)  # otherwise one line per poll
# One MCP server process with a fake Gemini that notes each question it is sent.
SERVER_PROCESS = """
import asyncio, os, time
from unittest.mock import patch
import httpx2
import server

def serve(self, request):
    if request.method == "POST":
        with open(os.environ["SENT"], "a") as sent:
            sent.write("x")
        time.sleep(0.5)  # long enough for the other processes to get here
    text = [{"type": "text", "text": "The answer"}]
    steps = [{"type": "model_output", "content": text}]
    reply = {"id": "a", "status": "completed", "steps": steps}
    return httpx2.Response(200, json=reply)

with patch.object(httpx2.HTTPTransport, "handle_request", serve):
    print(asyncio.run(server.youtube_ask("aircAruvnKk", "Why?")))
"""
USAGE = {
    "total_input_tokens": 1_000,
    "total_tool_use_tokens": 9_000,
    "total_output_tokens": 500,
    "total_thought_tokens": 1_500,
}  # 10,000 in and 2,000 out: 0.015 + 0.015 = 0.03 USD


def running():
    return 200, {"status": "in_progress"}


def completed(text="The answer", usage=USAGE):
    steps = [{"type": "model_output", "content": [{"type": "text", "text": text}]}]
    return 200, {"status": "completed", "steps": steps, "usage": usage}


def refused(code, message="No"):
    return code, {"error": {"code": code, "message": message}}


class AskTests(unittest.IsolatedAsyncioTestCase):
    """youtube_ask with the real Gemini SDK, faking only HTTP and the clock."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache_dir = Path(tmp.name)
        env = {"CACHE_DIR": tmp.name, "GEMINI_API_KEY": FAKE_KEY}
        self.start(patch.dict(os.environ, env))
        os.environ.pop("GEMINI_DAILY_LIMIT_USD", None)
        # Not the developer's own settings.
        self.config = self.cache_dir / "config.toml"
        self.start(patch.object(gemini_ask, "CONFIG_PATH", self.config))
        self.start(patch("gemini_key._keychain_read", None))
        self.key = FAKE_KEY  # the one that requests must carry

        self.now = datetime(2026, 5, 1, 12, 0).astimezone()
        test = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return test.now

        self.start(patch.object(gemini_ask, "datetime", Clock))
        self.start(patch.object(gemini_ask, "monotonic", lambda: test.now.timestamp()))
        self.start(patch.object(gemini_ask, "sleep", self.pass_time))

        # What each model answers when polled; the last one repeats.
        self.replies: dict[str, list[Outcome]] = {
            "gemini-helium": [completed()],
            "gemini-4-hydrogen": [],
        }
        # What sending to each model returns, when it is not accepted.
        self.refusals: dict[str, Outcome] = {}
        self.sent: list[dict] = []
        self.lock = threading.Lock()  # calls at the same time run in threads
        self.start(
            patch.object(httpx2.HTTPTransport, "handle_request", side_effect=self.serve)
        )

    def start(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def pass_time(self, seconds):
        with self.lock:
            self.now += timedelta(seconds=seconds)

    def serve(self, request):
        with self.lock:
            return self.reply_to(request)

    def reply_to(self, request):
        self.assertEqual(request.headers["x-goog-api-key"], self.key)
        if request.method == "POST":
            body = json.loads(request.read())
            self.sent.append(body)
            outcome = self.refusals.get(body["model"], running())
            interaction_id = f"id-{body['model']}"
        else:
            interaction_id = request.url.path.rsplit("/", 1)[1]
            replies = self.replies[interaction_id.removeprefix("id-")]
            outcome = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(outcome, Exception):
            raise outcome
        code, payload = outcome
        return httpx2.Response(code, json={"id": interaction_id, **payload})

    async def ask(self, question="What is shown?", **args):
        return await server.youtube_ask(VIDEO_ID, question, **args)

    def models_sent(self):
        return [body["model"] for body in self.sent]

    async def spend(self, usd):
        """Ask a question that costs this much, then forget that it was sent."""
        usage = {"total_input_tokens": round(usd / 1.5 * 1_000_000)}
        replies = self.replies
        self.replies = {"gemini-helium": [completed(usage=usage)]}
        self.assertIn("The answer", await self.ask(f"Costs {usd}"))
        self.replies = replies
        self.sent.clear()


class AnswerTests(AskTests):
    async def test_answers_and_saves_the_answer_with_its_cost(self):
        output = await self.ask()

        for text in (
            "The answer",
            "What is shown?",
            "- Model: gemini-helium",
            "- Asked at: 2026-05-01T12:00:00",
            "- Tokens: 10000 in, 2000 out",
            "- Estimated cost: $0.0300",
        ):
            self.assertIn(text, output)
        path = Path(output.splitlines()[-1].removeprefix("Answer saved to: "))
        self.assertEqual(path.parent, self.cache_dir / VIDEO_ID / "answers")
        self.assertIn("The answer", path.read_text(encoding="utf-8"))
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])

    async def test_picks_how_gemini_reads_the_video(self):
        clip = {"type": "static", "start_offset": "90.000s", "end_offset": "95.500s"}
        cases = [
            ({"question": ""}, "auto"),
            ({}, "agentic"),
            ({"start": "01:30", "end": "[01:35.5]"}, clip),
        ]
        for args, processing in cases:
            with self.subTest(args=args):
                await self.ask(**args)
                video, prompt = self.sent[-1]["input"][0]["content"]
                self.assertEqual(video["processing"], processing)
                self.assertIn(VIDEO_ID, video["uri"])
                asked = args.get("question", "What is shown?") or "概略"
                self.assertIn(asked, prompt["text"])
                self.assertIs(self.sent[-1]["background"], True)

    async def test_saves_the_overview_beside_the_transcript(self):
        await self.ask("")

        overview = self.cache_dir / VIDEO_ID / "overview.md"
        self.assertIn("The answer", overview.read_text(encoding="utf-8"))

    async def test_sends_the_same_question_only_once_until_its_file_is_deleted(self):
        await self.ask()
        os.environ["GEMINI_API_KEY"] = ""
        with patch("gemini_key.sys.platform", "linux"):
            repeated = await self.ask(" What is shown? ")
        os.environ["GEMINI_API_KEY"] = FAKE_KEY

        self.assertIn("The answer", repeated)
        self.assertIn("no new cost", repeated)
        self.assertEqual(len(self.sent), 1)

        await self.ask(start="10", end="20")
        await self.ask("Another question")
        self.assertEqual(len(self.sent), 3)

        Path(repeated.splitlines()[-1].split(": ", 1)[1]).unlink()
        await self.ask()
        self.assertEqual(len(self.sent), 4)

    async def test_rejects_bad_arguments_before_sending(self):
        cases = [
            ({"start": "10"}, "both start and end"),
            ({"question": "", "start": "10", "end": "20"}, "needs a question"),
            ({"start": "20", "end": "10"}, "Invalid range"),
            ({"start": "soon", "end": "20"}, "Invalid timestamp"),
            ({"start": "0", "end": "10:01"}, "longer than 10 minutes"),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                self.assertIn(message, await self.ask(**args))
        self.assertIn("video ID", await server.youtube_ask("nope", "Why?"))
        self.assertEqual(self.sent, [])

    async def test_says_how_to_set_up_a_missing_key(self):
        os.environ["GEMINI_API_KEY"] = ""
        with patch("gemini_key.sys.platform", "linux"):
            self.assertIn("GEMINI_API_KEY", await self.ask())
        self.assertEqual(self.sent, [])


class WaitingTests(AskTests):
    async def test_collects_a_slow_answer_on_a_later_call_without_resending(self):
        self.replies["gemini-helium"] = [running()]
        before = self.now
        first = await self.ask()

        self.assertIn("Call again with the same arguments", first)
        self.assertLessEqual(self.now - before, timedelta(seconds=45))

        self.replies["gemini-helium"] = [completed()]
        self.assertIn("The answer", await self.ask())
        self.assertEqual(len(self.sent), 1)

    async def test_keeps_waiting_through_errors_while_polling(self):
        self.replies["gemini-helium"] = [
            httpx2.ReadTimeout("slow"),
            refused(503),
            refused(404),
            refused(429, "Quota"),
            completed(),
        ]

        self.assertIn("The answer", await self.ask())
        self.assertEqual(self.models_sent(), ["gemini-helium"])

    async def test_calls_at_the_same_time_send_one_question(self):
        self.replies["gemini-helium"] = [running(), running(), completed()]

        outputs = await asyncio.gather(*(self.ask() for _ in range(4)))

        for output in outputs:
            self.assertIn("The answer", output)
        self.assertEqual(len(self.sent), 1)

    @unittest.skipIf(sys.platform == "win32", "no lock across processes on Windows")
    def test_server_processes_at_the_same_time_send_one_question(self):
        sent = self.cache_dir / "sent"
        env = {
            **os.environ,
            "SENT": str(sent),
            "PYTHONPATH": str(ROOT),
            "GEMINI_DAILY_LIMIT_USD": "1",  # instead of the developer's own setting
        }
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", SERVER_PROCESS],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            for _ in range(3)
        ]
        for process in processes:
            self.assertIn("The answer", process.communicate(timeout=30)[0])
        self.assertEqual(sent.read_text(), "x")

    async def test_says_which_receipt_to_delete_when_it_is_unreadable(self):
        self.replies["gemini-helium"] = [running()]
        await self.ask("")
        receipt = self.cache_dir / VIDEO_ID / "overview.json"
        receipt.write_text("{bad")

        self.assertIn(str(receipt), await self.ask(""))
        self.assertEqual(len(self.sent), 1)

    async def test_starts_over_when_gemini_no_longer_has_the_answer(self):
        self.replies["gemini-helium"] = [running()]
        await self.ask()
        self.now += timedelta(days=60)
        self.replies["gemini-helium"] = [refused(404)]

        self.assertIn("no longer has the answer", await self.ask())

        self.replies["gemini-helium"] = [completed()]
        self.assertIn("The answer", await self.ask())
        self.assertEqual(len(self.sent), 2)


class FailureTests(AskTests):
    async def test_uses_the_second_model_when_the_first_fails(self):
        cases = {
            "refused": (refused(429, "Quota"), [completed()]),
            "failed later": (running(), [running(), (200, {"status": "failed"})]),
            "empty": (running(), [completed(text=" \n")]),
        }
        for name, (accepted, replies) in cases.items():
            with self.subTest(name):
                self.sent.clear()
                self.refusals = {"gemini-helium": accepted}
                self.replies = {
                    "gemini-helium": replies,
                    "gemini-4-hydrogen": [completed("Second")],
                }
                output = await self.ask(name)

                self.assertIn("Second", output)
                self.assertIn("- Model: gemini-4-hydrogen", output)
                self.assertEqual(
                    self.models_sent(), ["gemini-helium", "gemini-4-hydrogen"]
                )

    async def test_reads_the_keychain_again_only_after_the_key_is_rejected(self):
        os.environ["GEMINI_API_KEY"] = ""
        self.start(patch("gemini_key.sys.platform", "darwin"))
        found = [
            subprocess.CompletedProcess(["security"], 0, key, "")
            for key in (FAKE_KEY, "second-key", "third-key")
        ]
        with patch("gemini_key.subprocess.run", side_effect=found) as read:
            for code in (402, 403):
                self.refusals["gemini-helium"] = refused(code)
                self.assertIn(str(code), await self.ask("First"))
            self.refusals.clear()
            self.assertIn("The answer", await self.ask("First"))
            self.assertEqual(read.call_count, 1)

            self.refusals["gemini-helium"] = refused(401)
            self.assertIn("rejected the API key", await self.ask("Second"))
            self.refusals.clear()
            self.key = "second-key"
            self.assertIn("The answer", await self.ask("Second"))
            self.assertEqual(read.call_count, 2)

            # Rejected while collecting an answer that was already sent for.
            self.sent.clear()
            self.replies["gemini-helium"] = [refused(401)]
            self.assertIn("rejected the API key", await self.ask("Third"))
            self.replies["gemini-helium"] = [completed()]
            self.key = "third-key"
            self.assertIn("The answer", await self.ask("Third"))
            self.assertEqual(read.call_count, 3)
            self.assertEqual(len(self.sent), 1)

    async def test_reports_both_reasons_and_other_tools_when_both_fail(self):
        failed = {"status": "failed", "errors": [{"message": "Cannot watch"}]}
        self.refusals["gemini-helium"] = refused(400, f"Bad video {FAKE_KEY}")
        self.replies["gemini-4-hydrogen"] = [(200, failed)]

        output = await self.ask()

        self.assertIn("gemini-helium: 400 Bad video <key>", output)
        self.assertIn("gemini-4-hydrogen: status failed; Cannot watch", output)
        self.assertIn("youtube_get_frame", output)

        self.refusals.clear()
        self.assertIn("The answer", await self.ask())

    async def test_an_unbilled_failure_leaves_room_for_the_second_model(self):
        await self.spend(0.8)
        self.replies = {
            "gemini-helium": [(200, {"status": "failed"})],
            "gemini-4-hydrogen": [completed("Second")],
        }

        self.assertIn("Second", await self.ask())

    async def test_says_why_the_first_failed_when_the_limit_stops_the_second(self):
        await self.spend(0.99)
        failed = {"status": "failed", "errors": [{"message": "Cannot watch"}]}
        self.replies["gemini-helium"] = [(200, {**failed, "usage": USAGE})]

        output = await self.ask()

        self.assertIn("gemini-helium: status failed; Cannot watch", output)
        self.assertIn("daily limit", output)
        self.assertEqual(self.models_sent(), ["gemini-helium"])

    async def test_does_not_try_the_second_model_for_account_errors(self):
        for code, message in ((401, "API key"), (402, "Add credit"), (403, "may not")):
            with self.subTest(code=code):
                self.sent.clear()
                self.refusals["gemini-helium"] = refused(code)
                self.assertIn(message, await self.ask())
                self.assertEqual(self.models_sent(), ["gemini-helium"])

    async def test_stops_at_once_at_the_monthly_spending_cap(self):
        cap = "Your project has exceeded its monthly spending cap. Please go to"
        self.refusals["gemini-helium"] = refused(429, cap)

        output = await self.ask()

        self.assertIn("aistudio.google.com/spend", output)
        self.assertIn("until the user raises the cap", output)
        self.assertEqual(self.models_sent(), ["gemini-helium"])

        # Raising the cap is enough: nothing about the refusal is remembered.
        self.refusals.clear()
        self.assertIn("The answer", await self.ask())

    async def test_collects_the_answer_after_the_cap_stopped_it(self):
        cap = "Your project has exceeded its monthly spending cap. Please go to"
        self.replies["gemini-helium"] = [refused(429, cap)]

        output = await self.ask()

        self.assertIn("aistudio.google.com/spend", output)
        self.assertIn("already sent", output)

        self.replies["gemini-helium"] = [completed()]
        self.assertIn("The answer", await self.ask())
        self.assertEqual(self.models_sent(), ["gemini-helium"])

    async def test_never_resends_by_itself_when_gemini_did_not_confirm(self):
        self.refusals["gemini-helium"] = httpx2.ReadTimeout("slow")

        self.assertIn("may or may not have been billed", await self.ask())
        self.assertEqual(self.models_sent(), ["gemini-helium"])


class DailyLimitTests(AskTests):
    async def test_stops_new_questions_at_one_dollar_until_the_next_day(self):
        await self.spend(0.96)
        await self.ask("Earlier")
        self.assertIn("The answer", await self.ask("Below the limit"))

        blocked = await self.ask("Over the limit")
        self.assertIn("daily limit ($1.00)", blocked)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("The answer", await self.ask("Earlier"))

        self.now += timedelta(days=1)
        self.assertIn("The answer", await self.ask("Over the limit"))

    async def test_limit_can_be_changed_in_the_config_file_at_any_time(self):
        await self.spend(1.5)
        self.assertIn(str(self.config), await self.ask())

        self.config.write_text("daily_limit_usd = 2")
        self.assertIn("The answer", await self.ask())

        self.config.write_text("daily_limit_usd = 1.25")
        self.assertIn("daily limit ($1.25)", await self.ask("Another"))
        self.config.write_text("daily_limit_usd = -0.0")
        self.assertIn("daily limit ($0.00)", await self.ask("Another"))
        self.config.write_text("# daily_limit_usd = 2")
        self.assertIn("daily limit ($1.00)", await self.ask("Another"))
        self.assertEqual(len(self.sent), 1)

    async def test_environment_variable_wins_over_the_config_file(self):
        await self.spend(1.5)
        os.environ["GEMINI_DAILY_LIMIT_USD"] = "2"
        for text in ("daily_limit_usd = 1", "not TOML"):
            with self.subTest(text=text):
                self.config.write_text(text)
                self.assertIn("The answer", await self.ask(f"With {text}"))

    async def test_sends_nothing_new_while_the_config_file_is_wrong(self):
        await self.ask("Earlier")
        secret = "not-to-be-shown"
        cases = [
            (f"daily_limit_usd = {secret}".encode(), "TOML"),
            (b"daily_limit_usd = 2 # \xff", "TOML"),
            (b"limit_usd = 2", "only daily_limit_usd"),
            (f'GEMINI_API_KEY = "{secret}"'.encode(), "only daily_limit_usd"),
            (f"{secret} = 2".encode(), "only daily_limit_usd"),
            (f'daily_limit_usd = "{secret}"'.encode(), "USD"),
            *(
                (f"daily_limit_usd = {value}".encode(), "USD")
                for value in ('"2"', "true", "-1", "nan", "inf", "[2]", "9" * 400)
            ),
        ]
        for content, reason in cases:
            with self.subTest(content=content):
                self.config.write_bytes(content)
                output = await self.ask("New")
                self.assertIn(str(self.config), output)
                self.assertIn(reason, output)
                self.assertNotIn(secret, output)
                self.assertIn("The answer", await self.ask("Earlier"))
        self.assertEqual(len(self.sent), 1)

        self.config.unlink()
        self.config.mkdir()  # exists, but cannot be read
        self.assertIn(str(self.config), await self.ask("New"))
        self.assertEqual(len(self.sent), 1)

    def test_error_about_the_config_file_does_not_carry_its_text(self):
        self.config.write_bytes(b"# not-to-be-shown \xff")
        with self.assertRaises(gemini_ask.AskError) as ctx:
            gemini_ask.ask(VIDEO_ID, self.cache_dir, "New")

        error: BaseException | None = ctx.exception
        while error:
            self.assertNotIn("not-to-be-shown", repr(error))
            error = error.__context__

    async def test_limit_can_be_changed_with_the_environment_variable(self):
        await self.spend(1.5)
        os.environ["GEMINI_DAILY_LIMIT_USD"] = "2"
        self.assertIn("The answer", await self.ask())

        for value in ("0", "abc", "nan", "-1"):
            with self.subTest(value=value):
                os.environ["GEMINI_DAILY_LIMIT_USD"] = value
                self.assertIn("GEMINI_DAILY_LIMIT_USD", await self.ask("Another"))
        self.assertEqual(len(self.sent), 1)

    async def test_counts_questions_whose_answer_was_never_collected(self):
        self.replies["gemini-helium"] = [running()]
        for i in range(4):
            await self.ask(f"Question {i}")

        self.assertIn("daily limit", await self.ask("One more"))
        self.assertEqual(len(self.sent), 4)

    async def test_does_not_count_questions_that_were_never_accepted(self):
        for outcome in (refused(401), httpx2.ConnectError("offline")):
            self.refusals["gemini-helium"] = outcome
            for _ in range(5):
                await self.ask()

        self.refusals.clear()
        self.assertIn("The answer", await self.ask())


class SecurityTests(AskTests):
    async def test_rejects_question_over_2000_characters_before_sending(self):
        too_long = await self.ask("a" * 2001)
        self.assertIn("2,000", too_long)
        self.assertEqual(self.sent, [])

        ok = await self.ask("a" * 2000)
        self.assertIn("The answer", ok)
        self.assertEqual(len(self.sent), 1)

    async def test_collects_saved_answer_and_receipt_for_previously_sent_long_question(
        self,
    ):
        long_saved = "s" * 2001
        with patch.object(gemini_ask, "MAX_QUESTION_CHARS", 3000):
            first = await self.ask(long_saved)
        self.assertIn("The answer", first)
        self.sent.clear()

        cached = await self.ask(long_saved)
        self.assertIn("Saved answer, no new cost", cached)
        self.assertEqual(self.sent, [])

        long_pending = "p" * 2001
        self.replies["gemini-helium"] = [running()]
        with patch.object(gemini_ask, "MAX_QUESTION_CHARS", 3000):
            waiting = await self.ask(long_pending)
        self.assertIn("still working", waiting)
        self.assertEqual(len(self.sent), 1)

        self.replies["gemini-helium"] = [completed("Paid long answer")]
        collected = await self.ask(long_pending)
        self.assertIn("Paid long answer", collected)
        self.assertEqual(len(self.sent), 1)

    async def test_rejects_question_containing_api_key_before_sending(self):
        # Built at runtime so secret scanners do not mistake fixtures for real keys.
        standard_key = "AIza" + "SyDummyKeyForSecurityTest0123456789"
        auth_key = "AQ." + "Ab8RN6DummyAuthKeyForSecurityTest0123456789"
        os.environ["GEMINI_API_KEY"] = ""
        with patch("gemini_key.sys.platform", "linux"):
            for candidate in (standard_key, auth_key):
                blocked = await self.ask(f"Please check {candidate}")
                self.assertIn("Remove secrets", blocked)
                self.assertNotIn(candidate, blocked)
        self.assertEqual(self.sent, [])

        os.environ["GEMINI_API_KEY"] = FAKE_KEY
        blocked_active = await self.ask(f"Leak {FAKE_KEY} please")
        self.assertIn("Remove secrets", blocked_active)
        self.assertNotIn(FAKE_KEY, blocked_active)
        self.assertEqual(self.sent, [])

    async def test_never_leaks_key_to_saved_files_stdio_or_logs(self):
        stdout, stderr, log_buf = io.StringIO(), io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(log_buf)
        root = logging.getLogger()
        old_level, old_http_level = root.level, HTTP_LOG.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        HTTP_LOG.setLevel(logging.DEBUG)
        try:
            with (
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                ok = await self.ask("Normal question")
                self.refusals["gemini-helium"] = refused(400, f"Bad {FAKE_KEY}")
                self.refusals["gemini-4-hydrogen"] = httpx2.ReadTimeout(
                    f"slow {FAKE_KEY}"
                )
                err = await self.ask("Failing question")
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
            HTTP_LOG.setLevel(old_http_level)

        self.assertIn("HTTP Request:", log_buf.getvalue())

        for stream in (
            ok,
            err,
            stdout.getvalue(),
            stderr.getvalue(),
            log_buf.getvalue(),
        ):
            self.assertNotIn(FAKE_KEY, stream)
        saved_files = [p for p in self.cache_dir.rglob("*") if p.is_file()]
        self.assertTrue(saved_files)
        for path in saved_files:
            self.assertNotIn(
                FAKE_KEY, path.read_text(encoding="utf-8", errors="ignore")
            )

    async def test_redacts_key_on_unexpected_exception(self):
        self.refusals["gemini-helium"] = RuntimeError(f"boom {FAKE_KEY}")

        output = await self.ask("Trigger unexpected")

        self.assertIn("<key>", output)
        self.assertNotIn(FAKE_KEY, output)

    async def test_corrupted_receipt_on_404_poll_drops_sdk_exception_context(self):
        self.replies["gemini-helium"] = [running()]
        await self.ask("")
        receipt = self.cache_dir / VIDEO_ID / "overview.json"
        self.now += timedelta(hours=2)

        original_reply_to = self.reply_to

        def corrupt_then_404(request):
            if request.method == "GET":
                receipt.write_text("{bad", encoding="utf-8")
                return httpx2.Response(
                    404, json={"error": {"code": 404, "message": "gone"}}
                )
            return original_reply_to(request)

        with patch.object(self, "reply_to", side_effect=corrupt_then_404):
            with self.assertRaises(gemini_ask.AskError) as ctx:
                gemini_ask.ask(VIDEO_ID, self.cache_dir, "")
        self.assertIsNone(ctx.exception.__context__)


if __name__ == "__main__":
    unittest.main()
