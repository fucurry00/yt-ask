import contextlib
import io
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import costs  # noqa: E402
from test_ask import VIDEO_ID, AskTests, completed, refused, running  # noqa: E402

USAGE = {
    "total_input_tokens": 1_000,
    "total_tool_use_tokens": 9_000,
    "total_output_tokens": 400,
    "total_thought_tokens": 1_600,
}  # 0.015 for input, 0.003 for the answer and 0.012 for thinking: 0.03 USD
BREAKDOWN = ["0.0150", "0.0030", "0.0120", "-"]


class CostsTests(AskTests):
    """scripts/costs.py on the log that youtube_ask leaves."""

    def setUp(self):
        super().setUp()
        self.log = self.cache_dir / "gemini_costs.jsonl"
        self.answer_after(1)

    def answer_after(self, polls):
        waiting = [running()] * polls
        self.replies["gemini-helium"] = [*waiting, completed(usage=USAGE)]

    def write_log(self, *lines):
        """Lines with a request, time and cost of their own unless given."""
        at = self.now.isoformat(timespec="seconds")
        self.log.write_text(
            "".join(
                json.dumps({"request": str(i), "at": at, "usd": 0.03, **line}) + "\n"
                for i, line in enumerate(lines)
            )
        )

    def write_old_log(self, *requests):
        """Lines from before the breakdown was logged: (request, usd) pairs."""
        self.write_log(
            *(
                {"request": request, "video_id": "oldVideo-01", "usd": usd}
                for request, usd in requests
            )
        )

    def report(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            costs.main()
        return out.getvalue()

    def rows(self):
        """The cells after the first one, by the first cell of each line."""
        lines = [line.split() for line in self.report().splitlines() if line]
        return {first: rest for first, *rest in lines}

    async def test_splits_the_cost_by_kind_day_and_video(self):
        await self.ask("")
        self.answer_after(2)
        await self.ask()
        self.now += timedelta(days=1)
        self.answer_after(3)
        await self.ask(start="01:30", end="01:50")

        rows = self.rows()

        one = ["1", "0.0300", "0.0300", *BREAKDOWN]
        self.assertEqual(rows["概略"], [*one, "-", "3秒"])
        self.assertEqual(rows["動画全体への質問"], [*one, "-", "6秒"])
        self.assertEqual(rows["範囲への質問"], [*one, "20秒", "9秒"])
        self.assertEqual(rows["2026-05-01"][:2], ["2", "0.0600"])
        self.assertEqual(rows["2026-05-02"][:2], ["1", "0.0300"])
        self.assertEqual(rows[VIDEO_ID][:3], ["3", "0.0900", "0.0300"])

    async def test_never_logs_the_question(self):
        await self.ask("Who wrote this secret?")

        self.assertNotIn("secret", self.log.read_text())

    async def test_reads_old_lines_next_to_new_ones(self):
        self.write_old_log(("a", 0.25), ("b", 0.25), ("a", 0.1), ("b", 0.2))
        await self.ask()

        rows = self.rows()

        unknown = ["2", "0.3000", "0.1500", "-", "-", "-", "0.3000", "-", "-"]
        self.assertEqual(rows["記録なし"], unknown)
        self.assertEqual(rows["oldVideo-01"], unknown)
        total = ["3", "0.3300", "0.1100", "0.0150", "0.0030", "0.0120", "0.3000"]
        self.assertEqual(rows["2026-05-01"][:7], total)

    async def test_old_lines_count_once_toward_the_daily_limit(self):
        self.write_old_log(("a", 0.25), ("b", 0.25), ("a", 0.72))
        self.assertIn("The answer", await self.ask("0.97 spent"))
        self.assertIn("daily limit", await self.ask("1.00 spent"))

    async def test_presumed_cost_is_replaced_when_the_answer_is_collected(self):
        self.replies["gemini-helium"] = [running()]
        await self.ask()

        self.assertEqual(self.rows()["動画全体への質問"][:2], ["1", "0.2500"])
        self.assertIn("仮の金額", self.report())

        self.replies["gemini-helium"] = [completed(usage=USAGE)]
        await self.ask()

        self.assertEqual(self.rows()["動画全体への質問"][:2], ["1", "0.0300"])
        self.assertNotIn("仮の金額", self.report())

    async def test_shows_the_time_only_when_the_answer_was_awaited(self):
        self.replies["gemini-helium"] = [running()]
        await self.ask("Already done when asked again")
        self.now += timedelta(hours=1)
        self.replies["gemini-helium"] = [completed(usage=USAGE)]
        await self.ask("Already done when asked again")

        self.assertEqual(self.rows()["動画全体への質問"][-1], "-")

        self.replies["gemini-helium"] = [running()]
        await self.ask("Still working when asked again")
        self.now += timedelta(seconds=15)
        self.answer_after(1)
        await self.ask("Still working when asked again")

        self.assertEqual(self.rows()["動画全体への質問"][-1], "63秒")

    async def test_never_logs_a_negative_time(self):
        self.replies["gemini-helium"] = [running()]
        await self.ask()
        self.now -= timedelta(hours=1)
        self.answer_after(1)
        await self.ask()

        self.assertEqual(self.rows()["動画全体への質問"][-1], "0秒")

    async def test_a_cost_with_its_breakdown_is_not_presumed(self):
        await self.ask()
        *_, last = self.log.read_text().splitlines()
        self.log.write_text(last + "\n")

        self.assertEqual(
            self.rows()["動画全体への質問"][2:6], ["0.0300", *BREAKDOWN[:3]]
        )
        self.assertNotIn("仮の金額", self.report())

    def test_counts_a_cost_without_a_usable_breakdown(self):
        tokens = {"tokens_in": 10_000, "tokens_answer": 400, "tokens_thinking": 1_600}
        without_answer = {k: v for k, v in tokens.items() if k != "tokens_answer"}
        for name, line in {
            "all zero": dict.fromkeys(tokens, 0),
            "missing": without_answer,
            "text": {**tokens, "tokens_answer": "400"},
            "negative": {**tokens, "tokens_answer": -400},
        }.items():
            with self.subTest(name):
                self.write_log(tokens, line)

                self.assertEqual(
                    self.rows()["合計"][:7],
                    ["2", "0.0600", "0.0300", *BREAKDOWN[:3], "0.0300"],
                )

    def test_counts_a_cost_whose_other_fields_are_unusable(self):
        for name, line in {
            "missing": {},
            "unknown": {"kind": "summary", "video_id": None},
            "wrong type": {
                "kind": ["clip"],
                "clip_seconds": "20",
                "seconds": "3",
            },
        }.items():
            with self.subTest(name):
                self.write_log(line)

                report = self.report()

                cells = ["1", "0.0300", "0.0300", "-", "-", "-", "0.0300", "-", "-"]
                unknown = [
                    line.split()[1:]
                    for line in report.splitlines()
                    if line.startswith("記録なし")
                ]
                self.assertEqual(unknown, [cells, cells])  # By kind and by video.
                self.assertEqual(self.rows()["合計"], cells)

    def test_keeps_a_space_between_columns(self):
        self.write_log({"usd": 10_000})

        self.assertEqual(self.rows()["合計"][:3], ["1", "10000.0000", "10000.0000"])

    async def test_leaves_out_requests_that_cost_nothing(self):
        self.refusals["gemini-helium"] = refused(429, "Quota")
        self.replies["gemini-4-hydrogen"] = [completed(usage=USAGE)]
        await self.ask()

        self.assertEqual(self.rows()["動画全体への質問"][:2], ["1", "0.0300"])

    def test_says_so_when_nothing_was_logged(self):
        self.assertIn(str(self.log), self.report())

    def test_only_reads_the_log(self):
        self.write_old_log(("a", 0.25), ("a", 0.1))
        before = self.log.read_bytes()
        self.report()
        self.assertEqual(self.log.read_bytes(), before)
        self.assertEqual(os.listdir(self.cache_dir), [self.log.name])
