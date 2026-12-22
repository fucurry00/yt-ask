import inspect
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from youtube_transcript_api import TranscriptList, YouTubeTranscriptApi

import server


class VideoIdExtractionTests(unittest.TestCase):
    def test_extracts_supported_youtube_url_forms(self):
        cases = {
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "https://www.youtube.com/watch?feature=share&v=dQw4w9WgXcQ&t=10": (
                "dQw4w9WgXcQ"
            ),
            "https://youtu.be/dQw4w9WgXcQ?si=abc": "dQw4w9WgXcQ",
            "https://www.youtube.com/embed/dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "https://www.youtube.com/v/dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "https://www.youtube.com/live/dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "https://youtube.com/live/dQw4w9WgXcQ?feature=share": "dQw4w9WgXcQ",
            "https://m.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
            "dQw4w9WgXcQ": "dQw4w9WgXcQ",
        }

        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(server._extract_video_id(value), expected)

    def test_rejects_invalid_video_id(self):
        cases = [
            "https://example.com/not-youtube",
            "https://notyoutube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?notv=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?preview=dQw4w9WgXcQ",
            "https://youtu.be/not-valid",
        ]

        for value in cases:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    server._extract_video_id(value)


class TranscriptFormattingTests(unittest.TestCase):
    def test_formats_transcript_without_timestamps_and_skips_blank_entries(self):
        entries = [
            {"text": "  first line  ", "start": 1.2, "duration": 1.0},
            {"text": "   ", "start": 2.2, "duration": 1.0},
            {"text": "second line", "start": 65.9, "duration": 1.0},
        ]

        self.assertEqual(
            server._format_transcript(entries, include_timestamps=False),
            "first line\nsecond line",
        )

    def test_formats_transcript_with_minute_second_timestamps(self):
        entries = [
            {"text": "intro", "start": 5.9, "duration": 1.0},
            {"text": "chapter", "start": 65.9, "duration": 1.0},
        ]

        self.assertEqual(
            server._format_transcript(entries, include_timestamps=True),
            "[00:05] intro\n[01:05] chapter",
        )


class OutputFormattingTests(unittest.TestCase):
    def test_build_output_uses_markdown_metadata_without_frontmatter(self):
        metadata = {
            "title": 'A "quoted" title\nnext line',
            "author": 'Creator "Name"',
            "upload_date": "20240501",
            "duration_seconds": 65,
            "description": "Short description",
        }
        transcript_info = {"language": "en", "source": "manual"}

        output = server._build_output(
            metadata,
            "Transcript body",
            transcript_info,
            "dQw4w9WgXcQ",
            cached=True,
            cached_at="2026-05-27",
        )

        self.assertFalse(output.startswith("---\n"))
        self.assertIn('# A "quoted" title next line', output)
        self.assertIn('- Author: Creator "Name"', output)
        self.assertIn("- Upload date: 2024-05-01", output)
        self.assertIn("- Duration: 1m5s", output)
        self.assertIn("- Cached: true", output)
        self.assertIn("- Cached at: 2026-05-27", output)
        self.assertIn("## Description\n\nShort description", output)
        self.assertIn("## Transcript\n\nTranscript body", output)

    def test_build_output_lists_chapters_when_present(self):
        metadata = {
            "title": "Title",
            "author": "Author",
            "chapters": [
                {"start_time": 0, "end_time": 67, "title": "Introduction"},
                {"start_time": 67, "end_time": 162, "title": "Series\npreview"},
                {"start_time": 3725, "end_time": 3800, "title": "Wrap up"},
            ],
        }

        output = server._build_output(
            metadata, "Transcript body", {"language": "en"}, "dQw4w9WgXcQ"
        )

        self.assertIn(
            "## Chapters\n\n"
            "- [00:00] Introduction\n"
            "- [01:07] Series preview\n"
            "- [01:02:05] Wrap up\n",
            output,
        )
        self.assertLess(output.index("## Chapters"), output.index("## Transcript"))

    def test_build_output_drops_chapters_it_cannot_read(self):
        metadata = {
            "title": "Title",
            "author": "Author",
            "chapters": [{"start_time": "not a number", "title": "Broken"}],
        }

        output = server._build_output(
            metadata, "Transcript body", {"language": "en"}, "dQw4w9WgXcQ"
        )

        self.assertNotIn("## Chapters", output)
        self.assertIn("## Transcript\n\nTranscript body", output)

    def test_build_output_omits_chapters_section_when_absent(self):
        output = server._build_output(
            {"title": "Title", "author": "Author", "chapters": []},
            "Transcript body",
            {"language": "en"},
            "dQw4w9WgXcQ",
        )

        self.assertNotIn("## Chapters", output)

    def test_build_limited_output_truncates_on_entry_boundary(self):
        metadata = {"title": "Title", "author": "Author"}
        transcript_info = {"language": "en", "source": "manual"}
        entries = [
            {"text": "short line", "start": 0.0, "duration": 1.0},
            {"text": "x" * 1000, "start": 1.0, "duration": 1.0},
            {"text": "third line", "start": 2.0, "duration": 1.0},
        ]

        output = server._build_limited_output(
            metadata,
            entries,
            transcript_info,
            "dQw4w9WgXcQ",
            include_timestamps=False,
            max_chars=400,
        )

        self.assertLessEqual(len(output), 400)
        self.assertIn("short line", output)
        self.assertNotIn("x" * 80, output)
        self.assertIn("打ち切りました", output)
        self.assertNotIn("## Continuation", output)

    def test_build_limited_output_returns_full_text_when_within_limit(self):
        metadata = {"title": "Title", "author": "Author"}
        transcript_info = {"language": "en", "source": "manual"}
        entries = [
            {"text": "first line", "start": 0.0, "duration": 1.0},
            {"text": "second line", "start": 1.0, "duration": 1.0},
        ]

        output = server._build_limited_output(
            metadata,
            entries,
            transcript_info,
            "dQw4w9WgXcQ",
            include_timestamps=False,
        )

        self.assertIn("first line\nsecond line", output)
        self.assertNotIn("打ち切りました", output)

    def test_build_limited_output_reports_empty_entries(self):
        output = server._build_limited_output(
            {"title": "Title", "author": "Author"},
            [],
            {"language": "en", "source": "manual"},
            "dQw4w9WgXcQ",
            include_timestamps=False,
        )

        self.assertIn("No transcript entries found.", output)

    def test_build_limited_output_respects_limit_when_first_entry_too_large(self):
        metadata = {"title": "Title", "author": "Author"}
        transcript_info = {"language": "en", "source": "manual"}
        entries = [
            {"text": "y" * 1000, "start": 0.0, "duration": 1.0},
            {"text": "later line", "start": 1.0, "duration": 1.0},
        ]

        output = server._build_limited_output(
            metadata,
            entries,
            transcript_info,
            "dQw4w9WgXcQ",
            include_timestamps=False,
            max_chars=300,
        )

        # Nothing fits in the budget: kept_lines stays empty (the loop breaks on
        # the oversized first entry, so "later line" is never reached), the upper
        # bound still holds, and the truncation note is present.
        self.assertLessEqual(len(output), 300)
        self.assertNotIn("y" * 80, output)
        self.assertNotIn("later line", output)
        self.assertIn("打ち切りました", output)

    def test_build_limited_output_respects_limit_with_timestamps(self):
        metadata = {"title": "Title", "author": "Author"}
        transcript_info = {"language": "en", "source": "manual"}
        entries = [
            {"text": f"line {i}", "start": float(i), "duration": 1.0}
            for i in range(200)
        ]

        output = server._build_limited_output(
            metadata,
            entries,
            transcript_info,
            "dQw4w9WgXcQ",
            include_timestamps=True,
            max_chars=500,
        )

        self.assertLessEqual(len(output), 500)
        self.assertIn("打ち切りました", output)
        self.assertIn("[00:00] line 0", output)

    def test_build_limited_output_clamps_even_when_header_exceeds_budget(self):
        # Degenerate case: metadata alone is larger than max_chars. The output
        # must still be clamped to the limit.
        metadata = {"title": "T", "author": "A", "description": "d" * 5000}
        transcript_info = {"language": "en", "source": "manual"}
        entries = [{"text": "body line", "start": 0.0, "duration": 1.0}]

        output = server._build_limited_output(
            metadata,
            entries,
            transcript_info,
            "dQw4w9WgXcQ",
            include_timestamps=False,
            max_chars=300,
        )

        self.assertLessEqual(len(output), 300)


class CacheTests(unittest.TestCase):
    def test_save_and_load_cache_round_trip(self):
        transcript_info = {
            "entries": [{"text": "hello", "start": 0.0, "duration": 1.0}],
            "language": "en",
            "source": "manual",
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(server.os.environ, {"CACHE_DIR": tmpdir}, clear=False):
                server._save_cache("dQw4w9WgXcQ", ["en"], transcript_info)
                loaded = server._load_cache("dQw4w9WgXcQ", ["en"])

        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["entries"], transcript_info["entries"])
        self.assertEqual(loaded["language"], "en")
        self.assertEqual(loaded["source"], "manual")
        self.assertEqual(loaded["ttl_days"], server.CACHE_TTL_DAYS)

    def test_load_cache_returns_none_for_expired_entry(self):
        class FakeDate(date):
            @classmethod
            def today(cls):
                return cls(2026, 5, 27)

        payload = {
            "entries": [{"text": "old", "start": 0.0, "duration": 1.0}],
            "language": "en",
            "source": "manual",
            "cached_at": "2025-01-01",
            "ttl_days": server.CACHE_TTL_DAYS,
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "dQw4w9WgXcQ_en.json"
            cache_path.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
            with (
                patch.dict(server.os.environ, {"CACHE_DIR": tmpdir}, clear=False),
                patch.object(server, "date", FakeDate),
            ):
                loaded = server._load_cache("dQw4w9WgXcQ", ["en"])

        self.assertIsNone(loaded)

    def test_load_cache_returns_none_for_corrupt_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "dQw4w9WgXcQ_en.json"
            cache_path.write_text("{not json", encoding="utf-8")
            with patch.dict(server.os.environ, {"CACHE_DIR": tmpdir}, clear=False):
                loaded = server._load_cache("dQw4w9WgXcQ", ["en"])

        self.assertIsNone(loaded)


class MetadataTests(unittest.TestCase):
    @staticmethod
    def completed(returncode=0, stdout="", stderr=""):
        return type(
            "Completed",
            (),
            {
                "returncode": returncode,
                "stdout": stdout,
                "stderr": stderr,
            },
        )()

    def test_get_metadata_falls_back_when_ytdlp_is_missing(self):
        with patch.object(server.importlib.util, "find_spec", return_value=None):
            metadata = server._get_metadata("dQw4w9WgXcQ")

        self.assertEqual(metadata["title"], "Unknown")
        self.assertEqual(metadata["author"], "Unknown")
        self.assertEqual(metadata["video_id"], "dQw4w9WgXcQ")
        self.assertEqual(metadata["metadata_error"]["type"], "yt_dlp_not_found")

    def test_get_metadata_uses_ytdlp_json_and_keeps_the_whole_description(self):
        completed = self.completed(
            stdout=json.dumps(
                {
                    "title": "Title",
                    "uploader": "Uploader",
                    "channel": "Channel",
                    "channel_url": "https://youtube.com/@channel",
                    "upload_date": "20240501",
                    "duration": 123,
                    # Longer than the 500-char cut this used to be subject to,
                    # and longer than YouTube's own 5000-char description limit.
                    "description": "x" * 6000,
                    "chapters": [{"start_time": 0, "title": "Intro"}],
                    "view_count": 42,
                    "language": "en-US",
                }
            ),
        )

        with (
            patch.object(server.subprocess, "run", return_value=completed),
        ):
            metadata = server._get_metadata("dQw4w9WgXcQ")

        self.assertEqual(metadata["title"], "Title")
        self.assertEqual(metadata["author"], "Uploader")
        self.assertEqual(metadata["channel_url"], "https://youtube.com/@channel")
        self.assertEqual(metadata["upload_date"], "20240501")
        self.assertEqual(metadata["duration_seconds"], 123)
        self.assertEqual(len(metadata["description"]), 6000)
        self.assertEqual(metadata["chapters"], [{"start_time": 0, "title": "Intro"}])
        self.assertEqual(metadata["view_count"], 42)
        self.assertEqual(metadata["original_language"], "en-US")
        self.assertEqual(metadata["video_id"], "dQw4w9WgXcQ")

    def test_get_metadata_runs_ytdlp_from_this_interpreter(self):
        completed = self.completed(stdout="{}")

        with patch.object(server.subprocess, "run", return_value=completed) as run:
            server._get_metadata("dQw4w9WgXcQ")

        self.assertEqual(run.call_args.args[0][:3], [sys.executable, "-m", "yt_dlp"])

    def test_get_metadata_reports_ytdlp_nonzero_exit(self):
        completed = self.completed(
            returncode=1,
            stderr="ERROR: Video unavailable",
        )

        with (
            patch.object(server.subprocess, "run", return_value=completed),
        ):
            metadata = server._get_metadata("dQw4w9WgXcQ")

        self.assertEqual(metadata["title"], "Unknown")
        self.assertEqual(metadata["metadata_error"]["type"], "yt_dlp_failed")
        self.assertEqual(metadata["metadata_error"]["returncode"], 1)
        self.assertIn("Video unavailable", metadata["metadata_error"]["stderr"])

    def test_get_metadata_reports_invalid_ytdlp_json(self):
        completed = self.completed(stdout="{bad json")

        with (
            patch.object(server.subprocess, "run", return_value=completed),
        ):
            metadata = server._get_metadata("dQw4w9WgXcQ")

        self.assertEqual(metadata["metadata_error"]["type"], "yt_dlp_invalid_json")
        self.assertIn("{bad json", metadata["metadata_error"]["stdout"])

    def test_get_metadata_reports_ytdlp_timeout(self):
        timeout = subprocess.TimeoutExpired(["yt-dlp"], timeout=15)

        with (
            patch.object(server.subprocess, "run", side_effect=timeout),
        ):
            metadata = server._get_metadata("dQw4w9WgXcQ")

        self.assertEqual(metadata["metadata_error"]["type"], "yt_dlp_timeout")
        self.assertEqual(metadata["metadata_error"]["timeout_seconds"], 15)


class TranscriptLanguageTests(unittest.TestCase):
    """Which captions _get_transcript picks, using the library's real TranscriptList."""

    @staticmethod
    def pick(manual=(), generated=(), original=""):
        def captions(codes, is_generated):
            return {
                code: SimpleNamespace(
                    language_code=code,
                    is_generated=is_generated,
                    fetch=lambda code=code: [
                        SimpleNamespace(text=code, start=1.234, duration=2.345)
                    ],
                )
                for code in codes
            }

        available = TranscriptList(
            "dQw4w9WgXcQ", captions(manual, False), captions(generated, True), []
        )
        with patch.object(YouTubeTranscriptApi, "list", return_value=available):
            return server._get_transcript("dQw4w9WgXcQ", ["ja", "en", "ko"], original)

    def test_prefers_languages_in_order_whatever_order_they_are_listed(self):
        result = self.pick(manual=["ko", "en", "ja"])

        self.assertEqual((result["language"], result["source"]), ("ja", "manual"))

    def test_prefers_manual_captions_over_a_higher_ranked_generated_language(self):
        result = self.pick(manual=["ko"], generated=["ja"])

        self.assertEqual((result["language"], result["source"]), ("ko", "manual"))

    def test_uses_generated_captions_when_no_manual_ones_match(self):
        result = self.pick(manual=["fr"], generated=["en"])

        self.assertEqual(
            (result["language"], result["source"]), ("en", "auto-generated")
        )

    def test_falls_back_to_any_available_language(self):
        result = self.pick(generated=["fr"])

        self.assertEqual(
            (result["language"], result["source"]), ("fr", "auto-generated")
        )

    def test_prefers_the_original_language_over_generated_dubs(self):
        for original, expected in (("en-US", "en"), ("ko", "ko"), ("ja", "ja")):
            with self.subTest(original=original):
                result = self.pick(generated=["ja", "en", "ko"], original=original)

                self.assertEqual(
                    (result["language"], result["source"]),
                    (expected, "auto-generated"),
                )

    def test_prefers_the_exact_regional_variant_of_the_original_language(self):
        result = self.pick(generated=["pt-PT", "pt-BR"], original="pt-BR")

        self.assertEqual(result["language"], "pt-BR")

    def test_keeps_the_manual_language_order_whatever_the_original_language(self):
        result = self.pick(manual=["en", "ja"], generated=["en"], original="en")

        self.assertEqual((result["language"], result["source"]), ("ja", "manual"))

    def test_prefers_manual_over_generated_in_the_original_language(self):
        result = self.pick(manual=["fr"], generated=["fr", "ja"], original="fr")

        self.assertEqual((result["language"], result["source"]), ("fr", "manual"))

    def test_ignores_an_original_language_without_generated_captions(self):
        # f84n5oFoZBc: yt-dlp reports "ru" for an English talk that has manual
        # Russian subtitles.
        result = self.pick(manual=["ru"], generated=["en"], original="ru")

        self.assertEqual(
            (result["language"], result["source"]), ("en", "auto-generated")
        )

    def test_returns_rounded_plain_entries(self):
        result = self.pick(manual=["en"])

        self.assertEqual(
            result["entries"], [{"text": "en", "start": 1.23, "duration": 2.35}]
        )

    def test_raises_when_the_video_has_no_captions(self):
        with self.assertRaisesRegex(RuntimeError, "No transcript available"):
            self.pick()


class ToolTests(unittest.IsolatedAsyncioTestCase):
    def test_youtube_get_transcript_exposes_only_url_and_timestamps(self):
        params = inspect.signature(server.youtube_get_transcript).parameters
        self.assertEqual(list(params), ["url", "include_timestamps"])
        self.assertIs(params["include_timestamps"].default, False)

    async def test_youtube_get_transcript_uses_cache_and_always_fetches_metadata(self):
        cached = {
            "entries": [{"text": "cached transcript", "start": 0.0, "duration": 1.0}],
            "language": "en",
            "source": "manual",
            "cached_at": "2026-05-27",
        }

        with (
            patch.object(server, "_load_cache", return_value=cached),
            patch.object(server, "_get_transcript") as get_transcript,
            patch.object(
                server,
                "_get_metadata",
                return_value={"title": "Title", "author": "Author"},
            ) as get_metadata,
        ):
            output = await server.youtube_get_transcript("dQw4w9WgXcQ")

        get_transcript.assert_not_called()
        get_metadata.assert_called_once_with("dQw4w9WgXcQ")
        self.assertIn("- Cached: true", output)
        self.assertIn("cached transcript", output)

    async def test_youtube_get_transcript_returns_readable_error_on_fetch_failure(self):
        with (
            patch.object(server, "_load_cache", return_value=None),
            patch.object(server, "_get_metadata", return_value={}),
            patch.object(
                server,
                "_get_transcript",
                side_effect=RuntimeError("no caps"),
            ),
        ):
            output = await server.youtube_get_transcript("dQw4w9WgXcQ")

        self.assertIn("Error: Could not retrieve transcript", output)
        self.assertIn("no caps", output)

    async def test_youtube_get_video_info_includes_metadata_error(self):
        metadata = {
            "title": "Unknown",
            "author": "Unknown",
            "video_id": "dQw4w9WgXcQ",
            "metadata_error": {
                "type": "yt_dlp_failed",
                "returncode": 1,
                "stderr": "ERROR",
            },
        }

        with patch.object(server, "_get_metadata", return_value=metadata):
            output = await server.youtube_get_video_info("dQw4w9WgXcQ")

        parsed = json.loads(output)
        self.assertEqual(parsed["metadata_error"]["type"], "yt_dlp_failed")


class CachedDubTests(unittest.IsolatedAsyncioTestCase):
    """When youtube_get_transcript replaces a saved dub with the original language."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = patch.object(server, "_get_cache_dir", return_value=Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def transcript(language, source="auto-generated", **extra):
        return {
            "entries": [{"text": f"{language} text", "start": 0.0, "duration": 1.0}],
            "language": language,
            "source": source,
            **extra,
        }

    def save(self, *args, **kwargs):
        server._save_cache(
            "dQw4w9WgXcQ", server.DEFAULT_LANGUAGES, self.transcript(*args, **kwargs)
        )

    async def call(self, original, fetch):
        """Run the tool; `fetch` is what YouTube returns, or an exception."""
        metadata = {"title": "Title", "original_language": original}
        with (
            patch.object(server, "_get_metadata", return_value=metadata),
            patch.object(server, "_get_transcript", side_effect=[fetch]) as get,
        ):
            output = await server.youtube_get_transcript("dQw4w9WgXcQ")
        return output, get

    async def test_replaces_a_saved_dub_once(self):
        self.save("ja")
        english = self.transcript("en", original_language="en-US")

        output, _ = await self.call("en-US", english)
        self.assertIn("en text", output)
        self.assertIn("- Original language: en-US", output)
        self.assertNotIn("- Cached: true", output)

        output, get = await self.call("en-US", AssertionError("refetched"))
        get.assert_not_called()
        self.assertIn("en text", output)

    async def test_does_not_refetch_when_the_original_has_no_captions(self):
        self.save("en", original_language="ru")

        output, get = await self.call("ru", AssertionError("refetched"))

        get.assert_not_called()
        self.assertIn("en text", output)

    async def test_keeps_saved_transcripts_that_are_not_known_dubs(self):
        for language, source, original in (
            ("en", "auto-generated", "en-US"),
            ("ja", "manual", "en-US"),
            ("ja", "auto-generated", ""),
        ):
            with self.subTest(language=language, source=source, original=original):
                self.save(language, source)

                _, get = await self.call(original, AssertionError("refetched"))

                get.assert_not_called()

    async def test_serves_the_saved_dub_when_the_refetch_fails(self):
        self.save("ja")

        output, get = await self.call("en-US", RuntimeError("offline"))

        get.assert_called_once()
        self.assertIn("ja text", output)
        self.assertIn("- Cached: true", output)


class FrameTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Per-test cache dir so a frame written by one test cannot be served
        # from disk by another (which would skip the mocked _extract_frame).
        self._tmp = tempfile.TemporaryDirectory()
        patcher = patch.object(
            server, "_get_cache_dir", return_value=Path(self._tmp.name)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    async def test_accepts_seconds_and_clock_timestamps(self):
        with (
            patch.object(server, "_stream_url", return_value="https://example/v.mp4"),
            patch.object(
                server, "_extract_frame", return_value=b"jpegbytes"
            ) as extract,
        ):
            for value in ("90", "01:30", "00:01:30", "20:14.5"):
                with self.subTest(value=value):
                    result = await server.youtube_get_frame("dQw4w9WgXcQ", value)
                    image, note = result
                    self.assertIsInstance(image, server.Image)
                    self.assertEqual(image.data, b"jpegbytes")
                    self.assertIn("Frame saved to:", note)
                    self.assertEqual(extract.call_args.args[1], value)

    async def test_serves_repeat_request_from_disk_without_reextracting(self):
        with (
            patch.object(server, "_stream_url", return_value="https://example/v.mp4"),
            patch.object(
                server, "_extract_frame", return_value=b"jpegbytes"
            ) as extract,
        ):
            await server.youtube_get_frame("dQw4w9WgXcQ", "90")
            result = await server.youtube_get_frame("dQw4w9WgXcQ", "90")

        image, _ = result
        self.assertEqual(image.data, b"jpegbytes")
        self.assertEqual(extract.call_count, 1)  # second call hit the disk cache

    async def test_rejects_timestamp_that_ffmpeg_would_read_as_an_option(self):
        # "[-i]" guards the bracket-stripping path specifically: stripping must
        # not smuggle an ffmpeg option past the validation that follows it.
        for hostile in ("-i", "[-i]", "[01:07] -y"):
            with self.subTest(timestamp=hostile):
                with patch.object(server, "_extract_frame") as extract:
                    result = await server.youtube_get_frame("dQw4w9WgXcQ", hostile)

                self.assertIsInstance(result, str)
                self.assertIn("Invalid timestamp", result)
                extract.assert_not_called()

    async def test_accepts_bracketed_timestamp_copied_from_transcript_output(self):
        with (
            patch.object(server, "_stream_url", return_value="https://example/v.mp4"),
            patch.object(
                server, "_extract_frame", return_value=b"jpegbytes"
            ) as extract,
        ):
            await server.youtube_get_frame("dQw4w9WgXcQ", "[01:07]")

        extract.assert_called_once_with("https://example/v.mp4", "01:07")

    async def test_reports_extraction_failure_as_text(self):
        with (
            patch.object(server, "_stream_url", return_value="https://example/v.mp4"),
            patch.object(server, "_extract_frame", side_effect=RuntimeError("boom")),
        ):
            result = await server.youtube_get_frame("dQw4w9WgXcQ", "90")

        self.assertIsInstance(result, str)
        self.assertIn("boom", result)


class StreamUrlTests(unittest.TestCase):
    def resolve(self, **result):
        completed = subprocess.CompletedProcess(
            [], result.get("code", 0), result.get("stdout", ""), result.get("stderr")
        )
        with patch.object(server.subprocess, "run", return_value=completed) as run:
            return server._stream_url("dQw4w9WgXcQ", "tv_simply"), run.call_args

    def test_runs_ytdlp_from_this_interpreter_with_the_given_client(self):
        _, call = self.resolve(stdout="https://example/v.mp4\n")

        cmd = call.args[0]
        self.assertEqual(cmd[:3], [sys.executable, "-m", "yt_dlp"])
        self.assertIn("youtube:player_client=tv_simply", cmd)
        self.assertEqual(cmd[-1], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_returns_the_first_url(self):
        url, _ = self.resolve(stdout="https://example/v.mp4\nhttps://example/a.m4a\n")

        self.assertEqual(url, "https://example/v.mp4")

    def test_raises_with_stderr_when_ytdlp_fails(self):
        with self.assertRaisesRegex(RuntimeError, "Video unavailable"):
            self.resolve(code=1, stderr="ERROR: Video unavailable")

    def test_raises_when_ytdlp_prints_no_url(self):
        with self.assertRaisesRegex(RuntimeError, "no stream URL"):
            self.resolve(stdout="\n")


class ExtractFrameWithFallbackTests(unittest.TestCase):
    FORBIDDEN = server._StreamForbidden("ffmpeg could not extract a frame: 403")

    def test_falls_through_to_next_client_after_a_persistent_403(self):
        with (
            patch.object(server, "FRAME_CLIENTS", ["a", "b"]),
            patch.object(server, "_stream_url", side_effect=lambda vid, c: f"url-{c}"),
            patch.object(
                server,
                "_extract_frame",
                side_effect=[self.FORBIDDEN, b"jpeg"],
            ) as extract,
        ):
            self.assertEqual(server._extract_frame_with_fallback("vid", "10"), b"jpeg")

        self.assertEqual(
            [c.args[0] for c in extract.call_args_list], ["url-a", "url-b"]
        )

    def test_falls_through_when_a_client_cannot_resolve(self):
        with (
            patch.object(server, "FRAME_CLIENTS", ["a", "b"]),
            patch.object(
                server,
                "_stream_url",
                side_effect=[RuntimeError("format is not available"), "url-b"],
            ),
            patch.object(server, "_extract_frame", return_value=b"jpeg") as extract,
        ):
            self.assertEqual(server._extract_frame_with_fallback("vid", "10"), b"jpeg")

        extract.assert_called_once_with("url-b", "10")

    def test_does_not_try_other_clients_on_a_timestamp_error(self):
        # A past-the-end timestamp fails on every client, so another yt-dlp
        # resolve would only add seconds and repeat the same error.
        bad = RuntimeError("ffmpeg could not extract a frame: Invalid argument")
        with (
            patch.object(server, "FRAME_CLIENTS", ["a", "b"]),
            patch.object(server, "_stream_url", return_value="u") as stream_url,
            patch.object(server, "_extract_frame", side_effect=bad),
        ):
            with self.assertRaisesRegex(RuntimeError, "Invalid argument"):
                server._extract_frame_with_fallback("vid", "10")

        stream_url.assert_called_once()

    def test_reports_every_client_error_when_all_fail(self):
        with (
            patch.object(server, "FRAME_CLIENTS", ["a", "b"]),
            patch.object(server, "_stream_url", return_value="u"),
            patch.object(server, "_extract_frame", side_effect=self.FORBIDDEN),
        ):
            with self.assertRaisesRegex(RuntimeError, r"\[a\].*\n\[b\]"):
                server._extract_frame_with_fallback("vid", "10")

    def test_lets_a_yt_dlp_timeout_reach_the_tool(self):
        # The tool turns TimeoutExpired into its own "Timed out" message.
        timeout = subprocess.TimeoutExpired("yt-dlp", 30)
        with (
            patch.object(server, "FRAME_CLIENTS", ["a", "b"]),
            patch.object(server, "_stream_url", side_effect=timeout) as stream_url,
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                server._extract_frame_with_fallback("vid", "10")

        stream_url.assert_called_once()


class ExtractFrameTests(unittest.TestCase):
    FORBIDDEN = subprocess.CompletedProcess(
        [], 8, b"", b"Server returned 403 Forbidden (access denied)"
    )

    def test_retries_the_same_url_after_a_403(self):
        ok = subprocess.CompletedProcess([], 0, b"jpeg", b"")
        with (
            patch.object(
                server.subprocess, "run", side_effect=[self.FORBIDDEN, ok]
            ) as run,
            patch.object(server.time, "sleep") as sleep,
        ):
            self.assertEqual(server._extract_frame("https://example/v", "10"), b"jpeg")

        self.assertEqual(run.call_count, 2)
        self.assertIn("https://example/v", run.call_args_list[1].args[0])
        sleep.assert_called_once_with(1)

    def test_gives_up_on_a_persistent_403(self):
        with (
            patch.object(server.subprocess, "run", return_value=self.FORBIDDEN) as run,
            patch.object(server.time, "sleep"),
        ):
            with self.assertRaisesRegex(server._StreamForbidden, "403"):
                server._extract_frame("https://example/v", "10")

        self.assertEqual(run.call_count, 3)

    def test_does_not_retry_other_errors(self):
        bad = subprocess.CompletedProcess([], 1, b"", b"Invalid duration for option ss")
        with (
            patch.object(server.subprocess, "run", return_value=bad) as run,
            patch.object(server.time, "sleep") as sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "Invalid duration") as ctx:
                server._extract_frame("https://example/v", "10")

        self.assertNotIsInstance(ctx.exception, server._StreamForbidden)
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()


class TranscriptFileTests(unittest.TestCase):
    def test_write_transcript_md_writes_timestamped_lines(self):
        entries = [
            {"text": "hello", "start": 0.0, "duration": 1.0},
            {"text": "", "start": 1.0, "duration": 1.0},
            {"text": "world", "start": 90.0, "duration": 1.0},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(server, "_get_cache_dir", return_value=Path(tmp)):
                path = server._write_transcript_md("vid00000001", entries)
            text = Path(path).read_text(encoding="utf-8")
        self.assertEqual(text, "[00:00] hello\n[01:30] world")


if __name__ == "__main__":
    unittest.main()
