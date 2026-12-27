import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from youtube_transcript_api import TranscriptList, YouTubeTranscriptApi

import server

VIDEO_ID = "dQw4w9WgXcQ"
REAL_FIND_SPEC = importlib.util.find_spec
FORBIDDEN_FFMPEG = subprocess.CompletedProcess(
    [], 8, b"", b"Server returned 403 Forbidden (access denied)"
)


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def _transcript_list(manual=(), generated=(), entries_by_code=None):
    """Build a real TranscriptList backed by lightweight caption stubs."""
    entries_by_code = entries_by_code or {}

    def captions(codes, is_generated):
        result = {}
        for code in codes:
            raw_entries = entries_by_code.get(code, [(code, 1.234, 2.345)])
            result[code] = SimpleNamespace(
                language_code=code,
                is_generated=is_generated,
                fetch=lambda items=raw_entries: [
                    SimpleNamespace(text=text, start=start, duration=duration)
                    for text, start, duration in items
                ],
            )
        return result

    return TranscriptList(
        VIDEO_ID,
        captions(manual, False),
        captions(generated, True),
        [],
    )


def _extract_transcript_file(output: str) -> Path:
    for line in output.splitlines():
        if line.startswith("- Transcript file: "):
            return Path(line.removeprefix("- Transcript file: ").strip())
    raise AssertionError(f"No '- Transcript file:' line in output:\n{output}")


class ServerSeamTestCase(unittest.IsolatedAsyncioTestCase):
    """Test server.py through its public MCP tools, mocking only system boundaries."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache_dir = Path(self._tmp.name)

        env_patch = patch.dict(
            os.environ, {"CACHE_DIR": str(self.cache_dir)}, clear=False
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.ytdlp_installed = True
        find_spec_patch = patch.object(
            server.importlib.util, "find_spec", side_effect=self._find_spec
        )
        find_spec_patch.start()
        self.addCleanup(find_spec_patch.stop)

        self.metadata_outcomes: list[object] = []
        self.stream_url_handler = None
        self.ffmpeg_handler: Callable[..., object] | None = None
        self.ytdlp_metadata_calls: list[list[str]] = []
        self.ytdlp_stream_calls: list[list[str]] = []
        self.ffmpeg_calls: list[list[str]] = []
        self.subprocess_envs: list[dict[str, str] | None] = []

        run_patch = patch.object(
            server.subprocess, "run", side_effect=self._run_subprocess
        )
        run_patch.start()
        self.addCleanup(run_patch.stop)

        sleep_patch = patch.object(server.time, "sleep")
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

        self.transcript_outcomes: list[object] = []
        self.transcript_list_calls: list[str] = []
        list_patch = patch.object(
            YouTubeTranscriptApi, "list", side_effect=self._list_transcripts
        )
        list_patch.start()
        self.addCleanup(list_patch.stop)

    def _find_spec(self, name, *args, **kwargs):
        if name == "yt_dlp":
            return object() if self.ytdlp_installed else None
        return REAL_FIND_SPEC(name, *args, **kwargs)

    def _run_subprocess(self, cmd, *args, **kwargs):
        self.subprocess_envs.append(kwargs.get("env"))
        if "--dump-json" in cmd:
            self.ytdlp_metadata_calls.append(cmd)
            if not self.metadata_outcomes:
                return _completed(
                    stdout=json.dumps({"title": "Title", "uploader": "Author"})
                )
            outcome = (
                self.metadata_outcomes.pop(0)
                if len(self.metadata_outcomes) > 1
                else self.metadata_outcomes[0]
            )
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        if "-g" in cmd and "yt_dlp" in cmd:
            self.ytdlp_stream_calls.append(cmd)
            if self.stream_url_handler is None:
                raise AssertionError(f"Unexpected yt-dlp stream call: {cmd}")
            client = next(
                arg.split("=", 1)[1]
                for arg in cmd
                if arg.startswith("youtube:player_client=")
            )
            outcome = self.stream_url_handler(client, cmd)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        if "-f" in cmd and "image2pipe" in cmd:
            self.ffmpeg_calls.append(cmd)
            if self.ffmpeg_handler is None:
                raise AssertionError(f"Unexpected ffmpeg call: {cmd}")
            stream_url = cmd[cmd.index("-i") + 1]
            timestamp = cmd[cmd.index("-ss") + 1]
            outcome = self.ffmpeg_handler(stream_url, timestamp, cmd)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        raise AssertionError(f"Unexpected subprocess command: {cmd}")

    def _list_transcripts(self, video_id):
        self.transcript_list_calls.append(video_id)
        if not self.transcript_outcomes:
            raise AssertionError(f"Unexpected transcript fetch for {video_id}")
        outcome = (
            self.transcript_outcomes.pop(0)
            if len(self.transcript_outcomes) > 1
            else self.transcript_outcomes[0]
        )
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def set_metadata(self, *payloads_or_outcomes):
        outcomes = []
        for item in payloads_or_outcomes:
            if isinstance(item, dict):
                outcomes.append(_completed(stdout=json.dumps(item)))
            else:
                outcomes.append(item)
        self.metadata_outcomes = outcomes

    def clear_saved(self):
        for path in self.cache_dir.iterdir():
            shutil.rmtree(path)

    def set_transcripts(self, *outcomes):
        self.transcript_outcomes = list(outcomes)


class ToolContractTests(ServerSeamTestCase):
    async def test_mcp_exposes_expected_tools_and_input_schemas(self):
        tools = {tool.name: tool for tool in await server.mcp.list_tools()}

        self.assertEqual(
            set(tools),
            {
                "youtube_get_transcript",
                "youtube_get_video_info",
                "youtube_get_frame",
                "youtube_ask",
            },
        )
        transcript_props = tools["youtube_get_transcript"].inputSchema["properties"]
        self.assertEqual(
            list(transcript_props), ["url", "include_timestamps", "start", "end"]
        )
        self.assertIs(transcript_props["include_timestamps"]["default"], False)
        self.assertEqual(
            list(tools["youtube_get_video_info"].inputSchema["properties"]),
            ["url"],
        )
        self.assertEqual(
            list(tools["youtube_get_frame"].inputSchema["properties"]),
            ["url", "timestamp"],
        )
        self.assertEqual(
            list(tools["youtube_ask"].inputSchema["properties"]),
            ["url", "question", "start", "end"],
        )


class VideoUrlTests(ServerSeamTestCase):
    async def test_accepts_supported_youtube_url_forms_and_angle_brackets(self):
        cases = [
            f"https://www.youtube.com/watch?v={VIDEO_ID}",
            f"https://www.youtube.com/watch?feature=share&v={VIDEO_ID}&t=10",
            f"https://youtu.be/{VIDEO_ID}?si=abc",
            f"https://www.youtube.com/embed/{VIDEO_ID}",
            f"https://www.youtube.com/v/{VIDEO_ID}",
            f"https://www.youtube.com/shorts/{VIDEO_ID}",
            f"https://www.youtube.com/live/{VIDEO_ID}",
            f"https://youtube.com/live/{VIDEO_ID}?feature=share",
            f"https://m.youtube.com/watch?v={VIDEO_ID}",
            f"https://music.youtube.com/watch?v={VIDEO_ID}",
            VIDEO_ID,
            f"<https://www.youtube.com/watch?v={VIDEO_ID}>",
        ]

        for value in cases:
            with self.subTest(value=value):
                self.clear_saved()
                self.ytdlp_metadata_calls.clear()
                output = await server.youtube_get_video_info(value)
                parsed = json.loads(output)
                self.assertEqual(parsed["video_id"], VIDEO_ID)
                self.assertEqual(
                    self.ytdlp_metadata_calls[-1][-1],
                    f"https://www.youtube.com/watch?v={VIDEO_ID}",
                )

    async def test_rejects_invalid_urls_across_all_tools(self):
        invalid_urls = [
            "https://example.com/not-youtube",
            f"https://notyoutube.com/watch?v={VIDEO_ID}",
            f"https://www.youtube.com/watch?notv={VIDEO_ID}",
            f"https://www.youtube.com/watch?preview={VIDEO_ID}",
            "https://youtu.be/not-valid",
        ]

        for value in invalid_urls:
            with self.subTest(value=value):
                transcript_out = await server.youtube_get_transcript(value)
                info_out = await server.youtube_get_video_info(value)
                frame_out = await server.youtube_get_frame(value, "10")

                for result in (transcript_out, info_out, frame_out):
                    self.assertIsInstance(result, str)
                    self.assertIn("Could not extract a YouTube video ID", result)

        self.assertEqual(self.ytdlp_metadata_calls, [])
        self.assertEqual(self.ytdlp_stream_calls, [])
        self.assertEqual(self.ffmpeg_calls, [])
        self.assertEqual(self.transcript_list_calls, [])


class VideoInfoTests(ServerSeamTestCase):
    async def test_returns_full_metadata_and_runs_ytdlp_from_this_interpreter(self):
        self.set_metadata(
            {
                "title": "Title",
                "uploader": "Uploader",
                "channel": "Channel",
                "channel_url": "https://youtube.com/@channel",
                "upload_date": "20240501",
                "duration": 123,
                # Longer than YouTube's own 5000-char limit to prove we never trim.
                "description": "x" * 6000,
                "chapters": [{"start_time": 0, "title": "Intro"}],
                "view_count": 42,
                "language": "en-US",
            }
        )

        parsed = json.loads(await server.youtube_get_video_info(VIDEO_ID))

        self.assertEqual(
            self.ytdlp_metadata_calls[0][:3], [sys.executable, "-m", "yt_dlp"]
        )
        self.assertEqual(parsed["title"], "Title")
        self.assertEqual(parsed["author"], "Uploader")
        self.assertEqual(parsed["channel_url"], "https://youtube.com/@channel")
        self.assertEqual(parsed["upload_date"], "20240501")
        self.assertEqual(parsed["duration_seconds"], 123)
        self.assertEqual(len(parsed["description"]), 6000)
        self.assertEqual(parsed["chapters"], [{"start_time": 0, "title": "Intro"}])
        self.assertEqual(parsed["view_count"], 42)
        self.assertEqual(parsed["original_language"], "en-US")
        self.assertEqual(parsed["video_id"], VIDEO_ID)

    async def test_reports_missing_ytdlp(self):
        self.ytdlp_installed = False

        parsed = json.loads(await server.youtube_get_video_info(VIDEO_ID))

        self.assertEqual(parsed["title"], "Unknown")
        self.assertEqual(parsed["author"], "Unknown")
        self.assertEqual(parsed["video_id"], VIDEO_ID)
        self.assertEqual(parsed["metadata_error"]["type"], "yt_dlp_not_found")
        self.assertEqual(self.ytdlp_metadata_calls, [])

    async def test_reports_ytdlp_nonzero_exit(self):
        self.set_metadata(_completed(returncode=1, stderr="ERROR: Video unavailable"))

        parsed = json.loads(await server.youtube_get_video_info(VIDEO_ID))

        self.assertEqual(parsed["title"], "Unknown")
        self.assertEqual(parsed["metadata_error"]["type"], "yt_dlp_failed")
        self.assertEqual(parsed["metadata_error"]["returncode"], 1)
        self.assertIn("Video unavailable", parsed["metadata_error"]["stderr"])

    async def test_reports_invalid_ytdlp_json(self):
        self.set_metadata(_completed(stdout="{bad json"))

        parsed = json.loads(await server.youtube_get_video_info(VIDEO_ID))

        self.assertEqual(parsed["metadata_error"]["type"], "yt_dlp_invalid_json")
        self.assertIn("{bad json", parsed["metadata_error"]["stdout"])

    async def test_reports_ytdlp_timeout(self):
        self.set_metadata(subprocess.TimeoutExpired(["yt-dlp"], timeout=15))

        parsed = json.loads(await server.youtube_get_video_info(VIDEO_ID))

        self.assertEqual(parsed["metadata_error"]["type"], "yt_dlp_timeout")
        self.assertEqual(parsed["metadata_error"]["timeout_seconds"], 15)


class SavedMetadataTests(ServerSeamTestCase):
    """How long youtube_get_video_info reuses what it saved."""

    async def info_at(self, moment: datetime) -> dict:
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment

        with patch.object(server, "datetime", Clock):
            return json.loads(await server.youtube_get_video_info(VIDEO_ID))

    def setUp(self):
        super().setUp()
        self.start = datetime(2026, 5, 1, 12, 0).astimezone()

    async def test_reuses_saved_metadata_for_seven_days_and_reports_its_age(self):
        self.set_metadata({"title": "Old"}, {"title": "New"})

        first = await self.info_at(self.start)
        within = await self.info_at(self.start + timedelta(days=7))
        after = await self.info_at(self.start + timedelta(days=7, seconds=1))

        self.assertEqual(datetime.fromisoformat(first["fetched_at"]), self.start, first)
        self.assertEqual(within, first)
        self.assertEqual(after["title"], "New")

    async def test_does_not_save_failures(self):
        self.set_metadata(_completed(returncode=1), {"title": "Recovered"})

        first = await self.info_at(self.start)
        second = await self.info_at(self.start)

        self.assertEqual(first["metadata_error"]["type"], "yt_dlp_failed")
        self.assertNotIn("fetched_at", first)
        self.assertEqual(second["title"], "Recovered")

    async def test_returns_expired_metadata_when_the_fetch_fails(self):
        self.set_metadata({"title": "Old"}, _completed(returncode=1))

        first = await self.info_at(self.start)
        later = await self.info_at(self.start + timedelta(days=30))

        self.assertEqual(later, first)

    async def test_recovers_from_unreadable_saved_metadata(self):
        self.set_metadata({"title": "First"}, {"title": "Second"})
        await self.info_at(self.start)
        for text in ("{bad", "[]", '{"fetched_at": "2026-05-01T12:00:00"}'):
            with self.subTest(text=text):
                (self.cache_dir / VIDEO_ID / "metadata.json").write_text(text)
                self.assertEqual((await self.info_at(self.start))["title"], "Second")


class TranscriptOutputTests(ServerSeamTestCase):
    async def test_formats_markdown_metadata_chapters_description_and_saved_file(self):
        self.set_metadata(
            {
                "title": 'A "quoted" title\nnext line',
                "uploader": 'Creator "Name"',
                "upload_date": "20240501",
                "duration": 65,
                "language": "en-US",
                "chapters": [
                    {"start_time": 0, "end_time": 67, "title": "Introduction"},
                    {"start_time": 67, "end_time": 162, "title": "Series\npreview"},
                    {"start_time": 3725, "end_time": 3800, "title": "Wrap up"},
                ],
                "description": "# Heading\nShort description",
            }
        )
        self.set_transcripts(
            _transcript_list(
                manual=["en"],
                entries_by_code={
                    "en": [
                        ("  first line  ", 5.9, 1.0),
                        ("   ", 10.0, 1.0),
                        ("second line", 90.0, 1.0),
                    ]
                },
            )
        )

        output = await server.youtube_get_transcript(VIDEO_ID)

        self.assertFalse(output.startswith("---\n"))
        self.assertIn('# A "quoted" title next line', output)
        self.assertIn('- Author: Creator "Name"', output)
        self.assertIn("- Original language: en-US", output)
        self.assertIn("- Upload date: 2024-05-01", output)
        self.assertIn("- Duration: 1m5s", output)
        self.assertIn(
            "## Chapters\n\n"
            "- [00:00] Introduction\n"
            "- [01:07] Series preview\n"
            "- [01:02:05] Wrap up\n",
            output,
        )
        self.assertLess(output.index("## Chapters"), output.index("## Transcript"))
        self.assertIn("## Description\n\n\\# Heading\nShort description", output)
        self.assertIn("## Transcript\n\nfirst line\nsecond line", output)
        self.assertNotIn("打ち切りました", output)

        saved_path = _extract_transcript_file(output)
        self.assertEqual(saved_path, self.cache_dir.resolve() / VIDEO_ID / "video.md")
        saved = saved_path.read_text(encoding="utf-8")
        self.assertIn('# A "quoted" title next line', saved)
        self.assertIn("- [01:02:05] Wrap up", saved)
        self.assertIn("## Transcript\n\n[00:05] first line\n[01:30] second line", saved)

    async def test_formats_inline_timestamps_when_requested(self):
        self.set_transcripts(
            _transcript_list(
                manual=["en"],
                entries_by_code={"en": [("intro", 5.9, 1.0), ("chapter", 65.9, 1.0)]},
            )
        )

        output = await server.youtube_get_transcript(VIDEO_ID, include_timestamps=True)

        self.assertIn("## Transcript\n\n[00:05] intro\n[01:05] chapter", output)

    async def test_omits_chapters_when_absent_or_unreadable(self):
        cases = {
            "empty": [],
            "malformed": [{"start_time": "not a number", "title": "Broken"}],
        }
        for name, chapters in cases.items():
            with self.subTest(name=name):
                self.clear_saved()
                self.set_metadata(
                    {"title": "Title", "uploader": "Author", "chapters": chapters}
                )
                self.set_transcripts(
                    _transcript_list(
                        manual=["en"],
                        entries_by_code={"en": [("Transcript body", 0.0, 1.0)]},
                    )
                )

                output = await server.youtube_get_transcript(VIDEO_ID)

                self.assertNotIn("## Chapters", output)
                self.assertIn("## Transcript\n\nTranscript body", output)

    async def test_reports_empty_transcript_entries(self):
        self.set_transcripts(
            _transcript_list(
                manual=["en"],
                entries_by_code={"en": [("   ", 0.0, 1.0)]},
            )
        )

        output = await server.youtube_get_transcript(VIDEO_ID)

        self.assertIn("No transcript entries found.", output)
        saved = _extract_transcript_file(output).read_text(encoding="utf-8")
        self.assertIn("No transcript entries found.", saved)

    async def test_returns_readable_error_on_fetch_failure(self):
        self.set_transcripts(RuntimeError("no caps"))

        output = await server.youtube_get_transcript(VIDEO_ID)

        self.assertIn("Error: Could not retrieve transcript", output)
        self.assertIn("no caps", output)

    async def test_truncates_on_entry_boundary_while_saving_full_transcript_file(self):
        self.set_transcripts(
            _transcript_list(
                manual=["en"],
                entries_by_code={
                    "en": [
                        ("short line", 0.0, 1.0),
                        ("x" * 20_000, 1.0, 1.0),
                        ("third line", 2.0, 1.0),
                    ]
                },
            )
        )

        output = await server.youtube_get_transcript(VIDEO_ID)

        self.assertLessEqual(len(output), 20_000)
        self.assertIn("short line", output)
        self.assertNotIn("x" * 80, output)
        self.assertIn("打ち切りました", output)
        self.assertNotIn("## Continuation", output)

        saved_text = _extract_transcript_file(output).read_text(encoding="utf-8")
        self.assertIn("[00:02] third line", saved_text)

    async def test_truncates_when_first_entry_exceeds_budget(self):
        self.set_transcripts(
            _transcript_list(
                manual=["en"],
                entries_by_code={
                    "en": [
                        ("y" * 20_000, 0.0, 1.0),
                        ("later line", 1.0, 1.0),
                    ]
                },
            )
        )

        output = await server.youtube_get_transcript(VIDEO_ID)

        self.assertLessEqual(len(output), 20_000)
        self.assertIn("y" * 80, output)
        self.assertNotIn("later line", output)
        self.assertIn('start="00:01"', output)

    async def test_truncates_with_timestamps_within_budget(self):
        entries = [(f"line {i} " + "a" * 500, float(i), 1.0) for i in range(500)]
        self.set_transcripts(
            _transcript_list(manual=["en"], entries_by_code={"en": entries})
        )

        output = await server.youtube_get_transcript(VIDEO_ID, include_timestamps=True)

        self.assertLessEqual(len(output), 20_000)
        self.assertIn("打ち切りました", output)
        self.assertIn("[00:00] line 0", output)

    async def test_drops_an_oversized_description_rather_than_the_transcript(self):
        self.set_metadata({"title": "T", "uploader": "A", "description": "d" * 25_000})
        self.set_transcripts(
            _transcript_list(
                manual=["en"],
                entries_by_code={"en": [("body line", 0.0, 1.0)]},
            )
        )

        output = await server.youtube_get_transcript(VIDEO_ID)

        self.assertLessEqual(len(output), 20_000)
        self.assertIn("## Transcript\n\nbody line", output)


class TranscriptRangeTests(ServerSeamTestCase):
    def setUp(self):
        super().setUp()
        self.set_metadata(
            {
                "title": "Title",
                "description": "Long description",
                "chapters": [{"start_time": 0, "title": "Intro"}],
            }
        )

    def set_entries(self, entries):
        self.set_transcripts(
            _transcript_list(manual=["en"], entries_by_code={"en": entries})
        )

    async def test_returns_only_lines_spoken_in_the_range(self):
        self.set_entries([(f"line {i}", i * 10.0, 10.0) for i in range(10)])
        cases = [
            ({"start": "00:35", "end": "50"}, [3, 4], "[00:35] - [00:50]"),
            ({"start": "[01:20]"}, [8, 9], "[01:20] - end"),
            ({"end": "20"}, [0, 1], "[00:00] - [00:20]"),
        ]
        for args, lines, label in cases:
            with self.subTest(args=args):
                output = await server.youtube_get_transcript(VIDEO_ID, **args)
                body = output.split("## Transcript\n\n")[1].split()
                self.assertEqual(body, " ".join(f"line {i}" for i in lines).split())
                self.assertIn(f"- Range: {label}", output)
                self.assertNotIn("Long description", output)
                self.assertNotIn("## Chapters", output)

                saved = _extract_transcript_file(output).read_text(encoding="utf-8")
                self.assertIn("line 0", saved)
                self.assertIn("line 9", saved)
                self.assertIn("Long description", saved)

    async def test_following_the_note_reads_a_long_transcript_to_the_end(self):
        lines = [f"line-{i} " + "a" * 90 for i in range(900)]
        self.set_entries([(line, i * 5.0, 5.0) for i, line in enumerate(lines)])

        seen: set[str] = set()
        start = ""
        for _ in range(10):
            output = await server.youtube_get_transcript(VIDEO_ID, start=start)
            self.assertLessEqual(len(output), 20_000)
            seen.update(line for line in output.splitlines() if line in lines)
            if 'start="' not in output:
                break
            start = output.split('start="')[1].split('"')[0]

        self.assertEqual(len(seen), 900)
        self.assertNotIn("打ち切りました", output)

    async def test_includes_a_line_without_duration_at_the_start(self):
        self.set_entries([("before", 5.0, 0.0), ("at start", 10.0, 0.0)])

        output = await server.youtube_get_transcript(VIDEO_ID, start="10")

        self.assertIn("## Transcript\n\nat start", output)

    async def test_labels_a_range_within_one_second(self):
        self.set_entries([("line", 35.0, 1.0)])

        output = await server.youtube_get_transcript(
            VIDEO_ID, start="00:35.5", end="00:35.9"
        )

        self.assertIn("- Range: [00:35.500] - [00:35.900]", output)

    async def test_the_note_continues_mid_second_and_keeps_the_end(self):
        self.set_entries(
            [("a" * 15_000, 10.1, 0.5), ("b" * 15_000, 10.75, 0.5), ("c", 30.0, 1.0)]
        )

        output = await server.youtube_get_transcript(VIDEO_ID, start="10", end="20")
        self.assertIn('start="00:10.750" end="00:20"', output)

        rest = await server.youtube_get_transcript(
            VIDEO_ID, start="00:10.750", end="20"
        )
        self.assertIn("b" * 15_000, rest)
        self.assertNotIn("打ち切りました", rest)

    async def test_rejects_bad_ranges_before_fetching(self):
        for args, message in (
            ({"start": "soon"}, "Invalid timestamp"),
            ({"end": "-5"}, "Invalid timestamp"),
            ({"start": "60", "end": "01:00"}, "Invalid range"),
        ):
            with self.subTest(args=args):
                output = await server.youtube_get_transcript(VIDEO_ID, **args)
                self.assertIn(message, output)
        self.assertEqual(self.ytdlp_metadata_calls, [])
        self.assertEqual(self.transcript_list_calls, [])


class TranscriptLanguageTests(ServerSeamTestCase):
    """Which captions youtube_get_transcript picks, using real TranscriptList."""

    async def pick(self, *, manual=(), generated=(), original=""):
        self.clear_saved()
        self.set_metadata(
            {"title": "Title", "uploader": "Author", "language": original}
        )
        self.set_transcripts(_transcript_list(manual=manual, generated=generated))
        return await server.youtube_get_transcript(VIDEO_ID)

    def assertPicked(self, output: str, language: str, source: str):
        self.assertIn(f"- Transcript language: {language}", output)
        self.assertIn(f"- Transcript source: {source}", output)

    async def test_prefers_manual_languages_in_order_whatever_order_listed(self):
        output = await self.pick(manual=["ko", "en", "ja"])
        self.assertPicked(output, "ja", "manual")

    async def test_prefers_manual_captions_over_higher_ranked_generated_language(self):
        output = await self.pick(manual=["ko"], generated=["ja"])
        self.assertPicked(output, "ko", "manual")

    async def test_uses_generated_captions_when_no_manual_ones_match(self):
        output = await self.pick(manual=["fr"], generated=["en"])
        self.assertPicked(output, "en", "auto-generated")

    async def test_falls_back_to_any_available_language(self):
        output = await self.pick(generated=["fr"])
        self.assertPicked(output, "fr", "auto-generated")

    async def test_prefers_the_original_language_over_generated_dubs(self):
        for original, expected in (("en-US", "en"), ("ko", "ko"), ("ja", "ja")):
            with self.subTest(original=original):
                output = await self.pick(
                    generated=["ja", "en", "ko"], original=original
                )
                self.assertPicked(output, expected, "auto-generated")

    async def test_prefers_exact_regional_variant_of_original_language(self):
        output = await self.pick(generated=["pt-PT", "pt-BR"], original="pt-BR")
        self.assertPicked(output, "pt-BR", "auto-generated")

    async def test_keeps_manual_language_order_whatever_the_original_language(self):
        output = await self.pick(manual=["en", "ja"], generated=["en"], original="en")
        self.assertPicked(output, "ja", "manual")

    async def test_prefers_manual_over_generated_in_the_original_language(self):
        output = await self.pick(manual=["fr"], generated=["fr", "ja"], original="fr")
        self.assertPicked(output, "fr", "manual")

    async def test_ignores_an_original_language_without_generated_captions(self):
        # f84n5oFoZBc: yt-dlp reports "ru" for an English talk that has manual
        # Russian subtitles.
        output = await self.pick(manual=["ru"], generated=["en"], original="ru")
        self.assertPicked(output, "en", "auto-generated")

    async def test_reports_error_when_video_has_no_captions(self):
        output = await self.pick()
        self.assertIn("Error: Could not retrieve transcript", output)
        self.assertIn("No transcript available", output)


class TranscriptCacheTests(ServerSeamTestCase):
    async def test_uses_saved_transcript_and_metadata_on_repeat_call(self):
        self.set_metadata(
            {"title": "First Title", "uploader": "Author"},
            AssertionError("should not refetch saved metadata"),
        )
        self.set_transcripts(
            _transcript_list(
                manual=["en"],
                entries_by_code={"en": [("cached transcript", 0.0, 1.0)]},
            ),
            AssertionError("should not refetch cached transcript"),
        )

        first = await server.youtube_get_transcript(VIDEO_ID)
        second = await server.youtube_get_transcript(VIDEO_ID)

        self.assertNotIn("- Cached: true", first)
        self.assertIn("# First Title", second)
        self.assertIn("- Cached: true", second)
        self.assertIn("cached transcript", second)
        self.assertEqual(len(self.transcript_list_calls), 1)
        self.assertEqual(len(self.ytdlp_metadata_calls), 1)

    async def test_refetches_when_cached_entry_is_expired(self):
        class Jan2025(date):
            @classmethod
            def today(cls):
                return cls(2025, 1, 1)

        class May2026(date):
            @classmethod
            def today(cls):
                return cls(2026, 5, 27)

        self.set_transcripts(
            _transcript_list(
                manual=["en"], entries_by_code={"en": [("old text", 0.0, 1.0)]}
            ),
            _transcript_list(
                manual=["en"], entries_by_code={"en": [("fresh text", 0.0, 1.0)]}
            ),
        )

        with patch.object(server, "date", Jan2025):
            await server.youtube_get_transcript(VIDEO_ID)

        with patch.object(server, "date", May2026):
            second = await server.youtube_get_transcript(VIDEO_ID)

        self.assertIn("fresh text", second)
        self.assertNotIn("- Cached: true", second)
        self.assertEqual(len(self.transcript_list_calls), 2)

    async def test_recovers_when_cache_file_is_corrupt_json(self):
        self.set_transcripts(
            _transcript_list(
                manual=["en"], entries_by_code={"en": [("initial", 0.0, 1.0)]}
            ),
            _transcript_list(
                manual=["en"], entries_by_code={"en": [("recovered", 0.0, 1.0)]}
            ),
        )

        await server.youtube_get_transcript(VIDEO_ID)
        json_files = list(self.cache_dir.rglob("*.json"))
        self.assertTrue(json_files)
        for path in json_files:
            path.write_text("{not json", encoding="utf-8")

        second = await server.youtube_get_transcript(VIDEO_ID)

        self.assertIn("recovered", second)
        self.assertNotIn("- Cached: true", second)

    async def test_replaces_a_saved_dub_once(self):
        # First call: yt-dlp fails, so the tool caches the Japanese dub without
        # knowing the original language.
        self.set_metadata(
            _completed(returncode=1, stderr="temporary error"),
            {"title": "Title", "uploader": "Author", "language": "en-US"},
        )
        self.set_transcripts(
            _transcript_list(
                generated=["ja", "en"],
                entries_by_code={"ja": [("ja dub", 0.0, 1.0)]},
            ),
            _transcript_list(
                generated=["ja", "en"],
                entries_by_code={"en": [("en original", 0.0, 1.0)]},
            ),
            AssertionError("should not refetch after replacing dub"),
        )

        first = await server.youtube_get_transcript(VIDEO_ID)
        self.assertIn("ja dub", first)

        second = await server.youtube_get_transcript(VIDEO_ID)
        self.assertIn("en original", second)
        self.assertIn("- Original language: en-US", second)
        self.assertNotIn("- Cached: true", second)

        third = await server.youtube_get_transcript(VIDEO_ID)
        self.assertIn("en original", third)
        self.assertIn("- Cached: true", third)
        self.assertEqual(len(self.transcript_list_calls), 2)

    async def test_does_not_refetch_when_original_language_has_no_captions(self):
        self.set_metadata({"title": "Title", "uploader": "Author", "language": "ru"})
        self.set_transcripts(
            _transcript_list(
                manual=["ru"],
                generated=["en"],
                entries_by_code={"en": [("en text", 0.0, 1.0)]},
            ),
            AssertionError("should not refetch"),
        )

        await server.youtube_get_transcript(VIDEO_ID)
        second = await server.youtube_get_transcript(VIDEO_ID)

        self.assertIn("en text", second)
        self.assertIn("- Cached: true", second)
        self.assertEqual(len(self.transcript_list_calls), 1)

    async def test_keeps_saved_transcripts_that_are_not_known_dubs(self):
        cases = [
            (
                "matching auto-generated language",
                {"language": "en-US"},
                _transcript_list(generated=["en", "ja"]),
                {"language": "en-US"},
            ),
            (
                "manual caption in another language",
                _completed(returncode=1),
                _transcript_list(manual=["ja"], generated=["en"]),
                {"language": "en-US"},
            ),
            (
                "unknown original language",
                _completed(returncode=1),
                _transcript_list(generated=["ja"]),
                {"language": ""},
            ),
        ]
        for name, first_meta, captions, second_meta in cases:
            with self.subTest(name=name):
                self.clear_saved()
                self.transcript_list_calls.clear()
                self.set_metadata(first_meta, second_meta)
                self.set_transcripts(captions, AssertionError("should not refetch"))

                await server.youtube_get_transcript(VIDEO_ID)
                second = await server.youtube_get_transcript(VIDEO_ID)

                self.assertIn("- Cached: true", second)
                self.assertEqual(len(self.transcript_list_calls), 1)

    async def test_serves_saved_dub_when_refetch_fails(self):
        self.set_metadata(
            _completed(returncode=1, stderr="temporary error"),
            {"title": "Title", "uploader": "Author", "language": "en-US"},
        )
        self.set_transcripts(
            _transcript_list(
                generated=["ja", "en"],
                entries_by_code={"ja": [("ja dub", 0.0, 1.0)]},
            ),
            RuntimeError("offline"),
        )

        await server.youtube_get_transcript(VIDEO_ID)
        second = await server.youtube_get_transcript(VIDEO_ID)

        self.assertEqual(len(self.transcript_list_calls), 2)
        self.assertIn("ja dub", second)
        self.assertIn("- Cached: true", second)


class FrameTests(ServerSeamTestCase):
    async def test_accepts_seconds_clock_and_bracketed_timestamps_with_locked_ytdlp(
        self,
    ):
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout="https://example/v.mp4\nhttps://example/a.m4a\n"
        )
        self.ffmpeg_handler = lambda url, ts, cmd: _completed(stdout=b"jpegbytes")

        cases = [
            ("90", "90.000"),
            ("01:30", "90.000"),
            ("00:01:30", "90.000"),
            ("20:14.5", "1214.500"),
            ("[01:07]", "67.000"),
            ("90:00", "5400.000"),  # ffmpeg rejects this as MM:SS
        ]
        for raw, expected_ts in cases:
            with self.subTest(timestamp=raw):
                self.clear_saved()
                self.ytdlp_stream_calls.clear()
                self.ffmpeg_calls.clear()

                result = await server.youtube_get_frame(VIDEO_ID, raw)
                self.assertIsInstance(result, list)
                image, note = result
                self.assertIsInstance(image, server.Image)
                self.assertEqual(image.data, b"jpegbytes")
                self.assertIn("Frame saved to:", note)
                self.assertEqual(
                    self.ytdlp_stream_calls[0][:3],
                    [sys.executable, "-m", "yt_dlp"],
                )
                self.assertIn("https://example/v.mp4", self.ffmpeg_calls[0])
                self.assertEqual(
                    self.ffmpeg_calls[0][self.ffmpeg_calls[0].index("-ss") + 1],
                    expected_ts,
                )

    async def test_serves_repeat_request_from_disk_without_reextracting(self):
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout="https://example/v.mp4\n"
        )
        self.ffmpeg_handler = lambda url, ts, cmd: _completed(stdout=b"jpegbytes")

        await server.youtube_get_frame(VIDEO_ID, "90")
        result = await server.youtube_get_frame(VIDEO_ID, "90")

        self.assertIsInstance(result, list)
        image, _ = result
        self.assertEqual(image.data, b"jpegbytes")
        self.assertEqual(len(self.ytdlp_stream_calls), 1)
        self.assertEqual(len(self.ffmpeg_calls), 1)

    def hold_ffmpeg(self):
        """Make ffmpeg wait for `release`, and count how many run at once."""
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout="https://example/v.mp4\n"
        )
        lock = threading.Lock()
        self.release, self.four_running = threading.Event(), threading.Event()
        self.frames: list[asyncio.Task] = []
        self.addAsyncCleanup(self.finish_frames)
        self.running = self.most_running = 0

        def extract(url, ts, cmd):
            with lock:
                self.running += 1
                self.most_running = max(self.most_running, self.running)
                if self.running == 4:
                    self.four_running.set()
            self.release.wait(timeout=5)
            with lock:
                self.running -= 1
            return _completed(stdout=f"jpeg {ts}".encode())

        self.ffmpeg_handler = extract

    async def finish_frames(self):
        """Wait for every thread, which would outlive the mocks and the folder."""
        self.release.set()
        for frame in self.frames:
            frame.cancel()
        # Four can meet in ffmpeg only once no thread is busy with an earlier frame.
        meeting, extract = threading.Barrier(4), self.ffmpeg_handler
        assert extract is not None  # hold_ffmpeg set it

        def meet(url, ts, cmd):
            if float(ts) >= 1000:
                meeting.wait(timeout=5)
            return extract(url, ts, cmd)

        self.ffmpeg_handler = meet
        await asyncio.gather(*self.start_frames(range(1000, 1004)))

    def start_frames(self, times):
        frames = [
            asyncio.create_task(server.youtube_get_frame(VIDEO_ID, str(t)))
            for t in times
        ]
        self.frames += frames
        return frames

    async def assert_four_running(self):
        self.assertTrue(await asyncio.to_thread(self.four_running.wait, 2))

    async def test_extracts_four_frames_at_once_and_no_more(self):
        self.hold_ffmpeg()
        frames = self.start_frames(range(8))
        await self.assert_four_running()
        await asyncio.sleep(0.1)  # time for a fifth to start, if it could
        self.release.set()

        self.assertEqual(
            [result[0].data for result in await asyncio.gather(*frames)],
            [f"jpeg {t}.000".encode() for t in range(8)],
        )
        self.assertEqual(self.most_running, 4)

    async def test_cancelled_frames_count_until_they_stop_and_waiting_ones_never_start(
        self,
    ):
        self.hold_ffmpeg()
        cancelled = self.start_frames(range(6))
        await self.assert_four_running()
        for frame in cancelled:
            frame.cancel()
        frames = self.start_frames(range(10, 14))
        await asyncio.sleep(0.1)  # time for a fifth to start, if it could
        self.release.set()
        await asyncio.gather(*frames)

        self.assertEqual(self.most_running, 4)
        self.assertEqual(len(self.ffmpeg_calls), 8)

    async def test_a_saved_frame_does_not_wait_for_the_ones_being_extracted(self):
        self.hold_ffmpeg()
        self.release.set()
        await server.youtube_get_frame(VIDEO_ID, "90")
        self.release.clear()
        frames = self.start_frames(range(5))
        await self.assert_four_running()

        saved = await asyncio.wait_for(server.youtube_get_frame(VIDEO_ID, "90"), 1)

        self.assertEqual(saved[0].data, b"jpeg 90.000")
        self.release.set()
        await asyncio.gather(*frames)

    async def test_returns_the_frame_and_leaves_no_file_when_saving_fails(self):
        self.hold_ffmpeg()
        self.release.set()
        with patch.object(server.os, "replace", side_effect=OSError("disk full")):
            result = await server.youtube_get_frame(VIDEO_ID, "90")

        self.assertEqual(result[0].data, b"jpeg 90.000")
        self.assertEqual([p for p in self.cache_dir.rglob("*") if p.is_file()], [])

    async def test_names_frames_by_time_and_shares_equal_times(self):
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout="https://example/v.mp4\n"
        )
        self.ffmpeg_handler = lambda url, ts, cmd: _completed(stdout=b"jpegbytes")

        for raw, name in (
            ("90", "00h01m30s.jpg"),
            ("01:30", "00h01m30s.jpg"),
            ("0:01.3", "00h00m01s300.jpg"),
            ("01:02:03", "01h02m03s.jpg"),
        ):
            with self.subTest(timestamp=raw):
                _, note = await server.youtube_get_frame(VIDEO_ID, raw)
                path = Path(note.removeprefix("Frame saved to: "))
                self.assertEqual(path, self.cache_dir / VIDEO_ID / "frames" / name)
                self.assertEqual(path.read_bytes(), b"jpegbytes")
        self.assertEqual(len(self.ffmpeg_calls), 3)

    async def test_rejects_timestamp_that_ffmpeg_would_read_as_an_option(self):
        for hostile in ("-i", "[-i]", "[01:07] -y"):
            with self.subTest(timestamp=hostile):
                result = await server.youtube_get_frame(VIDEO_ID, hostile)

                self.assertIsInstance(result, str)
                self.assertIn("Invalid timestamp", result)

        self.assertEqual(self.ytdlp_stream_calls, [])
        self.assertEqual(self.ffmpeg_calls, [])

    async def test_retries_same_url_after_transient_403(self):
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout="https://example/v.mp4\n"
        )
        responses = iter([FORBIDDEN_FFMPEG, _completed(stdout=b"jpeg")])
        self.ffmpeg_handler = lambda url, ts, cmd: next(responses)

        result = await server.youtube_get_frame(VIDEO_ID, "10")

        self.assertIsInstance(result, list)
        self.assertEqual(result[0].data, b"jpeg")
        self.assertEqual(len(self.ytdlp_stream_calls), 1)
        self.assertEqual(len(self.ffmpeg_calls), 2)
        self.assertIn("https://example/v.mp4", self.ffmpeg_calls[1])
        self.sleep.assert_called_once_with(1)

    async def test_falls_back_to_next_client_after_persistent_403(self):
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout=f"https://example/{client}.mp4\n"
        )
        self.ffmpeg_handler = lambda url, ts, cmd: (
            FORBIDDEN_FFMPEG
            if url == "https://example/default.mp4"
            else _completed(stdout=b"jpeg")
        )

        result = await server.youtube_get_frame(VIDEO_ID, "10")

        self.assertIsInstance(result, list)
        self.assertEqual(result[0].data, b"jpeg")
        urls_tried = [cmd[cmd.index("-i") + 1] for cmd in self.ffmpeg_calls]
        self.assertEqual(
            urls_tried,
            [
                "https://example/default.mp4",
                "https://example/default.mp4",
                "https://example/default.mp4",
                "https://example/web_embedded.mp4",
            ],
        )

    async def test_falls_back_when_first_client_cannot_resolve_stream_url(self):
        cases = {
            "nonzero exit": _completed(
                returncode=1, stderr="ERROR: Requested format is not available"
            ),
            "empty stdout": _completed(stdout="\n"),
        }
        for name, first_response in cases.items():
            with self.subTest(name=name):
                self.clear_saved()
                self.ytdlp_stream_calls.clear()
                self.ffmpeg_calls.clear()

                self.stream_url_handler = lambda client, cmd, resp=first_response: (
                    resp
                    if client == "default"
                    else _completed(stdout="https://example/web.mp4\n")
                )
                self.ffmpeg_handler = lambda url, ts, cmd: _completed(stdout=b"jpeg")

                result = await server.youtube_get_frame(VIDEO_ID, "10")

                self.assertIsInstance(result, list)
                self.assertEqual(result[0].data, b"jpeg")
                self.assertEqual(len(self.ffmpeg_calls), 1)
                self.assertIn("https://example/web.mp4", self.ffmpeg_calls[0])

    async def test_does_not_retry_or_fall_back_on_non_403_ffmpeg_error(self):
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout="https://example/default.mp4\n"
        )
        self.ffmpeg_handler = lambda url, ts, cmd: _completed(
            returncode=1, stderr=b"Invalid duration for option ss"
        )

        result = await server.youtube_get_frame(VIDEO_ID, "10")

        self.assertIsInstance(result, str)
        self.assertIn("Invalid duration", result)
        self.assertEqual(len(self.ytdlp_stream_calls), 1)
        self.assertEqual(len(self.ffmpeg_calls), 1)
        self.sleep.assert_not_called()

    async def test_redacts_signed_stream_url_from_ffmpeg_error(self):
        secret_url = "https://googlevideo.example/videoplayback?sig=SECRET_TOKEN"
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout=f"{secret_url}\n"
        )
        self.ffmpeg_handler = lambda url, ts, cmd: _completed(
            returncode=1,
            stderr=f"{secret_url}: Invalid argument".encode(),
        )

        result = await server.youtube_get_frame(VIDEO_ID, "10")

        self.assertIsInstance(result, str)
        self.assertIn("<stream>", result)
        self.assertNotIn("SECRET_TOKEN", result)

    async def test_reports_every_client_error_when_all_clients_fail(self):
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout=f"https://example/{client}.mp4\n"
        )
        self.ffmpeg_handler = lambda url, ts, cmd: FORBIDDEN_FFMPEG

        result = await server.youtube_get_frame(VIDEO_ID, "10")

        self.assertIsInstance(result, str)
        self.assertIn("[default]", result)
        self.assertIn("[web_embedded]", result)
        self.assertIn("[tv_simply]", result)

    async def test_reports_timeout_without_trying_more_clients(self):
        self.stream_url_handler = lambda client, cmd: subprocess.TimeoutExpired(cmd, 30)

        result = await server.youtube_get_frame(VIDEO_ID, "10")

        self.assertEqual(result, f"Timed out fetching a frame for video {VIDEO_ID}.")
        self.assertEqual(len(self.ytdlp_stream_calls), 1)

    async def test_strips_gemini_keys_from_child_process_environments(self):
        self.stream_url_handler = lambda client, cmd: _completed(
            stdout="https://example/v.mp4\n"
        )
        self.ffmpeg_handler = lambda url, ts, cmd: _completed(stdout=b"jpegbytes")

        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "secret-gemini", "GOOGLE_API_KEY": "secret-google"},
            clear=False,
        ):
            await server.youtube_get_video_info(VIDEO_ID)
            await server.youtube_get_frame(VIDEO_ID, "10")

        self.assertEqual(len(self.subprocess_envs), 3)
        for env in self.subprocess_envs:
            self.assertIsNotNone(env)
            assert env is not None
            self.assertNotIn("GEMINI_API_KEY", env)
            self.assertNotIn("GOOGLE_API_KEY", env)


if __name__ == "__main__":
    unittest.main()
