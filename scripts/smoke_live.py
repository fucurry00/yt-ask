"""Manual live smoke check against real YouTube, yt-dlp, and ffmpeg.

Run locally after upgrading yt-dlp or changing YouTube-facing code:

    uv run python scripts/smoke_live.py [URL_OR_VIDEO_ID] [--timestamp 10]

Excluded from CI because cloud IPs frequently hit YouTube bot/rate blocks.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402

# Verified English video with auto-generated captions and 720p frames (PR #26).
DEFAULT_VIDEO_ID = "jVBlkOF8sHk"
DEFAULT_TIMESTAMP = "10"
TARGET_MIN_HEIGHT = 720

_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
_STANDALONE_MARKERS = frozenset({0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7})


def parse_jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Return (width, height) from a JPEG byte stream, or None if invalid."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    pos = 2
    size = len(data)
    while pos < size:
        while pos < size and data[pos] != 0xFF:
            pos += 1
        while pos < size and data[pos] == 0xFF:
            pos += 1
        if pos >= size:
            return None
        marker = data[pos]
        pos += 1
        if marker in (0xD9, 0xDA):  # EOI / SOS
            return None
        if marker in _STANDALONE_MARKERS:
            continue
        if pos + 2 > size:
            return None
        seg_len = int.from_bytes(data[pos : pos + 2], "big")
        if seg_len < 2 or pos + seg_len > size:
            return None
        if marker in _SOF_MARKERS:
            if seg_len < 7:
                return None
            height = int.from_bytes(data[pos + 3 : pos + 5], "big")
            width = int.from_bytes(data[pos + 5 : pos + 7], "big")
            return (width, height)
        pos += seg_len
    return None


def _parse_bullet(output: str, prefix: str) -> str:
    for line in output.splitlines():
        if line.startswith(prefix):
            return line.removeprefix(prefix).strip()
    return ""


async def run_smoke(target: str, timestamp: str, *, is_default: bool) -> int:
    failures: list[str] = []
    warnings: list[str] = []

    with tempfile.TemporaryDirectory(prefix="yt-ask-smoke-") as tmpdir:
        os.environ["CACHE_DIR"] = tmpdir

        print(f"Target: {target} (timestamp={timestamp})")
        print()

        # 1. youtube_get_video_info
        info_raw = await server.youtube_get_video_info(target)
        try:
            info = json.loads(info_raw)
        except json.JSONDecodeError:
            failures.append(f"video_info returned non-JSON: {info_raw[:200]}")
            info = {}
        else:
            if info.get("metadata_error"):
                failures.append(f"video_info metadata_error: {info['metadata_error']}")
            elif info.get("title", "Unknown") == "Unknown":
                failures.append("video_info title was 'Unknown'")
            else:
                print(
                    "[PASS] youtube_get_video_info: "
                    f"title={info.get('title')!r}, "
                    f"original_language={info.get('original_language')!r}"
                )

        # 2. youtube_get_transcript
        transcript_out = await server.youtube_get_transcript(target)
        if transcript_out.startswith(("Error:", "Could not extract")):
            failures.append(f"transcript failed: {transcript_out.splitlines()[0]}")
        elif "## Transcript\n\n" not in transcript_out:
            failures.append("transcript output missing '## Transcript' section")
        else:
            body = transcript_out.split("## Transcript\n\n", 1)[1].strip()
            lang = _parse_bullet(transcript_out, "- Transcript language:")
            source = _parse_bullet(transcript_out, "- Transcript source:")
            orig = _parse_bullet(transcript_out, "- Original language:")
            if not body or body == "No transcript entries found.":
                failures.append("transcript body was empty")
            elif (
                is_default
                and orig.lower().startswith("en")
                and not lang.startswith("en")
            ):
                failures.append(
                    "default video returned non-English transcript "
                    f"(language={lang!r}, source={source!r}, original={orig!r})"
                )
            else:
                print(
                    "[PASS] youtube_get_transcript: "
                    f"language={lang!r}, source={source!r}, "
                    f"original={orig!r}, body_chars={len(body)}"
                )

        # 3. youtube_get_frame
        frame_out = await server.youtube_get_frame(target, timestamp)
        if not isinstance(frame_out, list) or not frame_out:
            failures.append(f"frame failed: {str(frame_out)[:200]}")
        elif not isinstance(frame_out[0], server.Image) or not frame_out[0].data:
            failures.append("frame did not return an Image with bytes")
        else:
            raw_bytes = frame_out[0].data
            dims = parse_jpeg_dimensions(raw_bytes)
            if dims is None:
                failures.append(
                    f"frame bytes ({len(raw_bytes)} B) were not a valid JPEG"
                )
            else:
                width, height = dims
                size_kib = len(raw_bytes) / 1024
                print(
                    "[PASS] youtube_get_frame: "
                    f"{width}x{height} JPEG ({size_kib:.1f} KiB)"
                )
                if height < TARGET_MIN_HEIGHT:
                    warnings.append(
                        f"frame height is {height}px (< {TARGET_MIN_HEIGHT}p); "
                        "yt-dlp may have fallen back from the default client"
                    )

    print()
    for msg in warnings:
        print(f"[WARN] {msg}")
    for msg in failures:
        print(f"[FAIL] {msg}")

    if failures:
        print(f"\nSmoke check FAILED ({len(failures)} failure(s)).")
        return 1
    if warnings:
        print(f"\nSmoke check PASSED with {len(warnings)} warning(s).")
        return 0
    print("Smoke check PASSED.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Manually verify yt-ask against live YouTube using an isolated cache."
        )
    )
    parser.add_argument(
        "target",
        nargs="?",
        default=DEFAULT_VIDEO_ID,
        help=f"YouTube URL or 11-character video ID (default: {DEFAULT_VIDEO_ID}).",
    )
    parser.add_argument(
        "--timestamp",
        default=DEFAULT_TIMESTAMP,
        help=f"Timestamp for frame extraction (default: {DEFAULT_TIMESTAMP}).",
    )
    args = parser.parse_args()
    is_default = args.target == DEFAULT_VIDEO_ID
    return asyncio.run(run_smoke(args.target, args.timestamp, is_default=is_default))


if __name__ == "__main__":
    raise SystemExit(main())
