"""YouTube Transcript MCP Server"""

import asyncio
import contextlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations

import gemini_ask

DEFAULT_LANGUAGES = ["ja", "en", "ko"]
MAX_TRANSCRIPT_CHARS = (
    20_000  # longer ones are read in parts, from video.md or by range
)
TRANSCRIPT_TTL_DAYS = 180
METADATA_TTL_DAYS = 7  # view counts, titles and descriptions change
NO_ENTRIES = "No transcript entries found."
VIDEO_ID_RE = re.compile(r"[a-zA-Z0-9_-]{11}")

# Seconds ("1234"), or MM:SS / HH:MM:SS, with optional fractional part.
TIMESTAMP_RE = re.compile(r"\d+(:\d{1,2}){0,2}(\.\d+)?")
# Video-only: frames need no audio, and it is smaller than 360p+audio.
# Capped at 720p, which resolves on-screen code where 360p does not.
# avc1 first: it decodes ~25% faster than the av01 of the same resolution.
# protocol^=http on every tier keeps yt-dlp off HLS, whose m3u8 manifest
# ffmpeg cannot open here. Each tier has been checked to decode.
FRAME_FORMAT = (
    "bv*[height<=720][vcodec^=avc1][protocol^=http]"
    "/bv*[height<=720][protocol^=http]"
    "/b[height<=720][protocol^=http]"
)
# Run as a module of this interpreter, never as a bare "yt-dlp" from PATH. Scripts
# in .venv/bin hardcode the venv's path, so moving the project breaks them and a
# PATH lookup then silently falls through to a system-wide yt-dlp.
YT_DLP = [sys.executable, "-m", "yt_dlp"]
_STRIPPED_SUBPROCESS_ENV = frozenset({"GEMINI_API_KEY", "GOOGLE_API_KEY"})


def _subprocess_env() -> dict[str, str]:
    """Environment for third-party child processes, without Gemini API keys."""
    return {k: v for k, v in os.environ.items() if k not in _STRIPPED_SUBPROCESS_ENV}


# Tried in order. "default" leaves the choice to yt-dlp, which changes its clients
# as YouTube changes: the only entry here that returned 720p when checked on
# 2026-12-22 (18 of 18 frames, 6 videos). It is not enough alone, because it has
# also been ANDROID_VR, whose URLs 403 any request without a bounded Range header,
# and ffmpeg sends "bytes=0-". The other two take open ranges but may be 360p only.
# All need yt-dlp-ejs plus a JS runtime (deno) to solve YouTube's challenges.
FRAME_CLIENTS = ["default", "web_embedded", "tv_simply"]
# A freshly issued web_embedded URL 403s for about a second before googlevideo
# serves it (measured: ~40% of first requests; all recovered on a 1s retry).
FRAME_403_ATTEMPTS = 3
# Agents ask for dozens of frames in one go. Each takes a yt-dlp run and an ffmpeg
# run (about 8s), so do several at once, but not so many that YouTube may object.
FRAMES_AT_ONCE = 4

# Threads of their own, so that a cancelled frame counts until its programs end.
_frame_pool = ThreadPoolExecutor(FRAMES_AT_ONCE, thread_name_prefix="frame")

mcp = FastMCP("yt-transcript-mcp")


def _validate_video_id(candidate: str, original: str) -> str:
    if VIDEO_ID_RE.fullmatch(candidate):
        return candidate

    raise ValueError(
        f"Could not extract a YouTube video ID from: {original!r}. "
        "Please provide a valid YouTube URL or 11-character video ID."
    )


def _extract_video_id(url_or_id: str) -> str:
    """Extract video ID from various YouTube URL formats or a bare ID."""
    url_or_id = url_or_id.strip()

    if VIDEO_ID_RE.fullmatch(url_or_id):
        return url_or_id

    parsed = urlparse(url_or_id)
    host = parsed.hostname.lower() if parsed.hostname else ""
    path_parts = [part for part in parsed.path.split("/") if part]

    if host == "youtu.be" and path_parts:
        return _validate_video_id(path_parts[0], url_or_id)

    is_youtube_host = host == "youtube.com" or host.endswith(".youtube.com")
    if is_youtube_host:
        if parsed.path == "/watch":
            query = parse_qs(parsed.query)
            if query.get("v"):
                return _validate_video_id(query["v"][0], url_or_id)
        if len(path_parts) >= 2 and path_parts[0] in {
            "embed",
            "live",
            "shorts",
            "v",
        }:
            return _validate_video_id(path_parts[1], url_or_id)

    raise ValueError(
        f"Could not extract a YouTube video ID from: {url_or_id!r}. "
        "Please provide a valid YouTube URL or 11-character video ID."
    )


def _same_language(a: str, b: str) -> bool:
    """Compare language codes without the region: yt-dlp's en-US is captions' en."""
    return a.split("-")[0].lower() == b.split("-")[0].lower()


def _find_original_captions(transcript_list, original_language: str):
    """Return captions in the language spoken in the video, or None.

    YouTube also auto-captions its dubbed audio tracks, so generated captions in
    another language transcribe the dub, not the speaker.
    """
    if not original_language:
        return None
    matches = [
        t for t in transcript_list if _same_language(t.language_code, original_language)
    ]
    # YouTube auto-captions the speaker's language, so without such a track the
    # reported language is probably wrong (f84n5oFoZBc: an English talk
    # reported as "ru", which has manual Russian subtitles).
    if not any(t.is_generated for t in matches):
        return None
    return min(
        matches, key=lambda t: (t.is_generated, t.language_code != original_language)
    )


def _get_transcript(
    video_id: str, languages: list[str], original_language: str = ""
) -> dict:
    """Fetch transcript using youtube-transcript-api.

    Manual captions in `languages` win, then the original language, then
    generated captions in `languages`, then anything available.
    """
    from youtube_transcript_api import YouTubeTranscriptApi

    transcript_list = YouTubeTranscriptApi().list(video_id)

    transcript = None
    source = "unknown"
    lang_found = "unknown"

    for lang in languages:
        try:
            transcript = transcript_list.find_manually_created_transcript([lang])
            source = "manual"
            lang_found = lang
            break
        except Exception:
            continue

    if transcript is None:
        transcript = _find_original_captions(transcript_list, original_language)
        if transcript is not None:
            source = "auto-generated" if transcript.is_generated else "manual"
            lang_found = transcript.language_code

    if transcript is None:
        for lang in languages:
            try:
                transcript = transcript_list.find_generated_transcript([lang])
                source = "auto-generated"
                lang_found = lang
                break
            except Exception:
                continue

    if transcript is None:
        try:
            available = list(transcript_list)
            if available:
                transcript = available[0]
                source = "auto-generated" if transcript.is_generated else "manual"
                lang_found = transcript.language_code
        except Exception:
            pass

    if transcript is None:
        raise RuntimeError(
            f"No transcript available for video {video_id}. "
            f"Tried languages: {languages}. "
            "The video may not have captions enabled."
        )

    entries = transcript.fetch()
    return {
        "entries": [
            {
                "text": e.text,
                "start": round(e.start, 2),
                "duration": round(e.duration, 2),
            }
            for e in entries
        ],
        "language": lang_found,
        "source": source,
        "original_language": original_language,
    }


def _metadata_error_response(video_id: str, metadata_error: dict) -> dict:
    return {
        "title": "Unknown",
        "author": "Unknown",
        "video_id": video_id,
        "metadata_error": metadata_error,
    }


def _get_metadata(video_id: str) -> dict:
    """Return saved metadata while it is fresh, else fetch and save it.

    Expired metadata still beats an error, so it is returned when the fetch
    fails; "fetched_at" tells its age. Failures are never saved.
    """
    saved = _load_metadata(video_id)
    if saved is not None:
        age = datetime.now().astimezone() - datetime.fromisoformat(saved["fetched_at"])
        if age <= timedelta(days=METADATA_TTL_DAYS):
            return saved

    metadata = _fetch_metadata(video_id)
    if "metadata_error" in metadata:
        return saved or metadata
    metadata["fetched_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    _write_json(_video_dir(video_id) / "metadata.json", metadata)
    return metadata


def _fetch_metadata(video_id: str) -> dict:
    """Fetch video metadata using yt-dlp --dump-json."""
    url = f"https://www.youtube.com/watch?v={video_id}"

    if importlib.util.find_spec("yt_dlp") is None:
        return _metadata_error_response(
            video_id,
            {
                "type": "yt_dlp_not_found",
                "message": f"yt-dlp is not installed for {sys.executable}",
            },
        )

    try:
        result = subprocess.run(
            [*YT_DLP, "--dump-json", "--skip-download", "--no-warnings", url],
            capture_output=True,
            text=True,
            timeout=15,
            env=_subprocess_env(),
        )
    except subprocess.TimeoutExpired as e:
        return _metadata_error_response(
            video_id,
            {
                "type": "yt_dlp_timeout",
                "message": str(e),
                "timeout_seconds": e.timeout,
            },
        )
    except Exception as e:
        return _metadata_error_response(
            video_id,
            {
                "type": "yt_dlp_exception",
                "message": str(e),
            },
        )

    if result.returncode != 0:
        return _metadata_error_response(
            video_id,
            {
                "type": "yt_dlp_failed",
                "returncode": result.returncode,
                "stderr": (result.stderr or "")[-2000:],
            },
        )

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        return _metadata_error_response(
            video_id,
            {
                "type": "yt_dlp_invalid_json",
                "message": str(e),
                "stdout": (result.stdout or "")[-2000:],
            },
        )

    return {
        "title": data.get("title", "Unknown"),
        "author": data.get("uploader") or data.get("channel") or "Unknown",
        "channel_url": data.get("channel_url", ""),
        "upload_date": data.get("upload_date", ""),
        "duration_seconds": data.get("duration"),
        "description": data.get("description", "") or "",
        # Capped like description: chapters are the only header section sized by
        # the video, and an oversized header would crowd out the transcript.
        "chapters": (data.get("chapters") or [])[:200],
        "view_count": data.get("view_count"),
        "original_language": data.get("language") or "",
        "video_id": video_id,
    }


def _parse_timestamp(given: str) -> float:
    """Convert a timestamp to seconds, or raise ValueError.

    Accepts "[MM:SS]" verbatim: that is how timestamps appear in the transcript
    and chapter output, so agents copy them across brackets and all.
    """
    timestamp = given.strip().strip("[]").strip()
    if not TIMESTAMP_RE.fullmatch(timestamp):
        raise ValueError(
            f"Invalid timestamp: {given!r}. "
            "Use seconds (90), MM:SS (01:30), or HH:MM:SS (00:01:30)."
        )
    total = 0.0
    for part in timestamp.split(":"):
        total = total * 60 + float(part)
    return total


def _select_range(entries: list[dict], start: float, end: float) -> list[dict]:
    """Return entries spoken at any moment from start until end."""
    return [
        e
        for e in entries
        # The first test keeps a line at the very start that has no duration.
        if e["start"] < end
        and (e["start"] >= start or e["start"] + e["duration"] > start)
    ]


def _format_timestamp(seconds: float) -> str:
    """Format seconds as [MM:SS], or [HH:MM:SS] past the hour mark."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"[{h:02d}:{m:02d}:{s:02d}]" if h > 0 else f"[{m:02d}:{s:02d}]"


def _format_exact_timestamp(seconds: float) -> str:
    """Format like _format_timestamp, keeping milliseconds: [MM:SS.mmm]."""
    whole, ms = divmod(round(seconds * 1000), 1000)
    formatted = _format_timestamp(whole)
    return f"{formatted[:-1]}.{ms:03d}]" if ms else formatted


def _format_line(entry: dict, include_timestamps: bool) -> str:
    """Format a single transcript entry into a readable line."""
    text = entry["text"].strip()
    if not include_timestamps:
        return text
    return f"{_format_timestamp(entry['start'])} {text}"


def _format_transcript(entries: list[dict], include_timestamps: bool) -> str:
    """Format transcript entries into readable text, skipping blank entries."""
    return "\n".join(
        _format_line(e, include_timestamps) for e in entries if e["text"].strip()
    )


def _markdown_metadata_value(value: object) -> str:
    """Return a single-line value for Markdown metadata bullets."""
    return " ".join(str(value).splitlines()).strip()


def _truncation_note(
    max_chars: int, next_start: float | None, end: float, transcript_file: str
) -> str:
    """Note appended when the transcript is truncated to fit max_chars.

    next_start is None when no line follows the cut.
    """
    more = ""
    if next_start is not None:
        args = f'start="{_format_exact_timestamp(next_start).strip("[]")}"'
        if end != math.inf:
            args += f' end="{_format_exact_timestamp(end).strip("[]")}"'
        more = f"続きは {args} を指定すると取得できます。"
    tail = f" 全文は {transcript_file} にあります。" if transcript_file else ""
    return (
        f"\n\n*※ 文字起こしが長いため、約{max_chars:,}文字で打ち切りました。"
        f"{more}{tail}*\n"
    )


def _build_output(
    metadata: dict,
    transcript_text: str,
    transcript_info: dict,
    video_id: str,
    *,
    cached: bool = False,
    cached_at: str = "",
    transcript_file: str = "",
) -> str:
    """Build the final Markdown output."""
    url = f"https://www.youtube.com/watch?v={video_id}"

    title = _markdown_metadata_value(metadata.get("title", "Unknown")) or "Unknown"
    metadata_lines = [
        f"- Author: {_markdown_metadata_value(metadata.get('author', 'Unknown'))}",
        f"- URL: {url}",
        f"- Video ID: {video_id}",
        (
            "- Transcript language: "
            f"{_markdown_metadata_value(transcript_info.get('language', 'unknown'))}"
        ),
        (
            "- Transcript source: "
            f"{_markdown_metadata_value(transcript_info.get('source', 'unknown'))}"
        ),
    ]

    if metadata.get("original_language"):
        metadata_lines.append(
            "- Original language: "
            f"{_markdown_metadata_value(metadata['original_language'])}"
        )
    if metadata.get("upload_date"):
        d = metadata["upload_date"]
        upload_date = f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else d
        metadata_lines.append(f"- Upload date: {_markdown_metadata_value(upload_date)}")
    if metadata.get("duration_seconds"):
        m, s = divmod(int(metadata["duration_seconds"]), 60)
        metadata_lines.append(f"- Duration: {m}m{s}s")

    if transcript_info.get("range"):
        metadata_lines.append(f"- Range: {transcript_info['range']}")

    if transcript_file:
        metadata_lines.append(f"- Transcript file: {transcript_file}")

    if cached:
        metadata_lines.append("- Cached: true")
        metadata_lines.append(f"- Cached at: {_markdown_metadata_value(cached_at)}")

    if metadata.get("metadata_error"):
        err = metadata["metadata_error"]
        metadata_lines.append(
            f"- Metadata error: {_markdown_metadata_value(err.get('type', 'unknown'))}"
        )

    chapters_section = ""
    if metadata.get("chapters"):
        try:
            chapter_lines = "\n".join(
                f"- {_format_timestamp(float(chapter.get('start_time') or 0))} "
                f"{_markdown_metadata_value(chapter.get('title', ''))}".rstrip()
                for chapter in metadata["chapters"]
            )
            chapters_section = f"\n## Chapters\n\n{chapter_lines}\n"
        except (AttributeError, TypeError, ValueError):
            # A chapters payload we cannot read must not sink the transcript,
            # which by this point is already written to disk.
            chapters_section = ""

    description_section = ""
    if metadata.get("description"):
        escaped = "\n".join(
            f"\\{line}" if line.startswith("#") else line
            for line in metadata["description"].splitlines()
        )
        description_section = f"\n## Description\n\n{escaped}\n"

    metadata_section = "\n".join(metadata_lines)
    return f"""# {title}

{metadata_section}
{chapters_section}{description_section}
## Transcript

{transcript_text}
"""


def _build_limited_output(
    metadata: dict,
    entries: list[dict],
    transcript_info: dict,
    video_id: str,
    *,
    include_timestamps: bool,
    cached: bool = False,
    cached_at: str = "",
    transcript_file: str = "",
    end: float = math.inf,
    max_chars: int = MAX_TRANSCRIPT_CHARS,
) -> str:
    """Build Markdown output, truncating on entry boundaries if too long."""
    display_entries = [entry for entry in entries if entry["text"].strip()]

    if not display_entries:
        return _build_output(
            metadata,
            NO_ENTRIES,
            transcript_info,
            video_id,
            cached=cached,
            cached_at=cached_at,
            transcript_file=transcript_file,
        )

    full_output = _build_output(
        metadata,
        _format_transcript(display_entries, include_timestamps),
        transcript_info,
        video_id,
        cached=cached,
        cached_at=cached_at,
        transcript_file=transcript_file,
    )
    if len(full_output) <= max_chars:
        return full_output

    # Too long: keep whole entries from the start until the budget runs out.
    # The character budget reserves room for the header and the truncation note.
    # The last entry has the longest timestamp and .999 gives it milliseconds, so
    # the real note is never longer.
    longest_start = int(display_entries[-1]["start"]) + 0.999
    note_size = len(_truncation_note(max_chars, longest_start, end, transcript_file))
    header_size = len(
        _build_output(
            metadata,
            "",
            transcript_info,
            video_id,
            cached=cached,
            cached_at=cached_at,
            transcript_file=transcript_file,
        )
    )
    budget = max_chars - header_size - note_size
    if budget <= 0 and (metadata.get("description") or metadata.get("chapters")):
        # They are in video.md too; the transcript and the note matter more here.
        return _build_limited_output(
            {**metadata, "description": "", "chapters": []},
            entries,
            transcript_info,
            video_id,
            include_timestamps=include_timestamps,
            cached=cached,
            cached_at=cached_at,
            transcript_file=transcript_file,
            end=end,
            max_chars=max_chars,
        )
    budget = max(0, budget)

    kept_lines: list[str] = []
    used = 0
    for entry in display_entries:
        line = _format_line(entry, include_timestamps)
        new_line_size = len(line) + (1 if kept_lines else 0)
        if used + new_line_size > budget:
            break
        kept_lines.append(line)
        used += new_line_size

    if not kept_lines:
        # Cut a line that is too long by itself, or the note would send the reader
        # back to it forever.
        kept_lines.append(_format_line(display_entries[0], include_timestamps)[:budget])

    following = display_entries[len(kept_lines) :]
    next_start = following[0]["start"] if following else None
    output = _build_output(
        metadata,
        "\n".join(kept_lines),
        transcript_info,
        video_id,
        cached=cached,
        cached_at=cached_at,
        transcript_file=transcript_file,
    ) + _truncation_note(max_chars, next_start, end, transcript_file)
    # Final safety clamp: unconditionally guarantee len(output) <= max_chars, even
    # if the title alone exceeds the budget.
    return output[:max_chars]


# ── Cache helpers ──────────────────────────────────────────────────────────────


def _get_cache_dir() -> Path:
    cache_env = os.environ.get("CACHE_DIR")
    if cache_env:
        return Path(cache_env)
    return Path(__file__).parent / ".transcript_cache"


def _video_dir(video_id: str) -> Path:
    """Folder holding everything saved about one video."""
    return _get_cache_dir() / video_id


def _write_json(path: Path, payload: dict) -> None:
    """Save payload as JSON. Failures are non-fatal: it is fetched again later."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def _load_metadata(video_id: str) -> dict | None:
    """Return saved metadata of any age, or None if missing or unreadable."""
    try:
        path = _video_dir(video_id) / "metadata.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        # Aware, or comparing it with the current time would raise.
        if datetime.fromisoformat(data["fetched_at"]).tzinfo is None:
            return None
        return data
    except Exception:
        return None


def _load_transcript(video_id: str) -> dict | None:
    """Return the saved transcript or None on miss, expiry, or corruption."""
    try:
        path = _video_dir(video_id) / "transcript.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if not all(k in data for k in ("entries", "language", "source", "cached_at")):
            return None
        cached_at = date.fromisoformat(data["cached_at"])
        if (date.today() - cached_at).days > TRANSCRIPT_TTL_DAYS:
            return None
        return data
    except Exception:
        return None


def _save_transcript(video_id: str, transcript_info: dict) -> None:
    payload = {
        "entries": transcript_info["entries"],
        "language": transcript_info["language"],
        "source": transcript_info["source"],
        "original_language": transcript_info.get("original_language", ""),
        "cached_at": date.today().isoformat(),
        "ttl_days": TRANSCRIPT_TTL_DAYS,
    }
    _write_json(_video_dir(video_id) / "transcript.json", payload)


def _is_stale_dub(cached: dict, original_language: str) -> bool:
    """Whether a cached transcript was picked without knowing the original language.

    True for entries saved before the original language was considered, or while
    yt-dlp was failing. An entry that records this original language already
    looked for it and found no captions, so refetching would change nothing.
    """
    return bool(
        original_language
        and cached["source"] == "auto-generated"
        and not _same_language(cached["language"], original_language)
        and cached.get("original_language") != original_language
    )


def _write_video_md(video_id: str, metadata: dict, transcript_info: dict) -> str:
    """Write metadata and the whole timestamped transcript for agents to Read/Grep.

    Returns the absolute path, or "" if writing failed (non-fatal: the inline
    transcript is still returned either way).
    """
    text = (
        _format_transcript(transcript_info["entries"], include_timestamps=True)
        or NO_ENTRIES
    )
    try:
        path = _video_dir(video_id) / "video.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            _build_output(metadata, text, transcript_info, video_id), encoding="utf-8"
        )
        return str(path.resolve())
    except Exception:
        return ""


def _frame_path(video_id: str, timestamp: float) -> Path:
    """Name frames by time, so "90" and "01:30" share one file: 00h01m30s.jpg."""
    seconds, ms = divmod(round(timestamp * 1000), 1000)
    minutes, s = divmod(seconds, 60)
    h, m = divmod(minutes, 60)
    fraction = f"{ms:03d}" if ms else ""
    name = f"{h:02d}h{m:02d}m{s:02d}s{fraction}.jpg"
    return _video_dir(video_id) / "frames" / name


# ── Frame extraction ──────────────────────────────────────────────────────────


def _stream_url(video_id: str, client: str) -> str:
    """Resolve a direct video stream URL via yt-dlp.

    The URL carries an `expire` param (hours), so it cannot be cached.
    """
    result = subprocess.run(
        [
            *YT_DLP,
            "--extractor-args",
            f"youtube:player_client={client}",
            "-f",
            FRAME_FORMAT,
            "-g",
            "--no-warnings",
            f"https://www.youtube.com/watch?v={video_id}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=_subprocess_env(),
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"yt-dlp could not resolve a stream URL: {result.stderr[-500:]}"
        )

    url = result.stdout.strip().splitlines()
    if not url:
        raise RuntimeError("yt-dlp returned no stream URL.")
    return url[0]


class _StreamForbidden(RuntimeError):
    """The stream URL still answered 403 after every retry: the client's fault."""


def _extract_frame(stream_url: str, timestamp: float) -> bytes:
    """Extract one JPEG frame at timestamp. ffmpeg range-reads only what it needs."""
    import imageio_ffmpeg  # type: ignore[import-untyped]

    cmd = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        "-nostdin",
        "-loglevel",
        "error",
        # -ss before -i seeks on the input, so ffmpeg fetches only the bytes
        # around the timestamp instead of streaming the whole video.
        # In seconds, because ffmpeg rejects MM:SS with 60 minutes or more.
        "-ss",
        f"{timestamp:.3f}",
        "-i",
        stream_url,
        "-frames:v",
        "1",
        "-q:v",
        "2",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
    ]
    for attempt in range(FRAME_403_ATTEMPTS):
        if attempt:
            time.sleep(1)
        result = subprocess.run(
            cmd, capture_output=True, timeout=120, env=_subprocess_env()
        )
        if result.returncode == 0 and result.stdout:
            return result.stdout
        # The signed stream URL is ~1000 chars and ffmpeg echoes it back on
        # failure, so drop it first or it crowds out the actual error.
        stderr = result.stderr.decode("utf-8", "replace").replace(
            stream_url, "<stream>"
        )
        message = f"ffmpeg could not extract a frame: {stderr.strip()[-500:]}"
        # Only the not-yet-live 403 is worth waiting out. Anything else (bad or
        # past-the-end timestamp) fails the same way on every retry and client.
        if "403 Forbidden" not in stderr:
            raise RuntimeError(message)
    raise _StreamForbidden(message)


def _extract_frame_with_fallback(video_id: str, timestamp: float) -> bytes:
    """Try each client in turn: YouTube's per-client 403s change without notice."""
    errors = []
    for client in FRAME_CLIENTS:
        # A timeout is not caught: it propagates to the tool's own timeout message.
        try:
            stream_url = _stream_url(video_id, client)
        except RuntimeError as e:
            errors.append(f"[{client}] {e}")
            continue
        try:
            return _extract_frame(stream_url, timestamp)
        except _StreamForbidden as e:
            errors.append(f"[{client}] {e}")
    raise RuntimeError("\n".join(errors))


def _extract_and_save(video_id: str, timestamp: float, path: Path) -> bytes:
    """Return the JPEG at timestamp, and save it to path if possible."""
    # Another call may have saved it while this one waited for its turn.
    if path.exists():
        return path.read_bytes()
    data = _extract_frame_with_fallback(video_id, timestamp)
    # Written at once, so that a call for the same frame never reads half a file.
    partial = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(data)
        os.replace(partial, path)
    except OSError:
        with contextlib.suppress(OSError):
            partial.unlink()
    return data


# ── MCP tools ─────────────────────────────────────────────────────────────────


@mcp.tool(
    name="youtube_get_transcript",
    # Keep this short: it is copied into the client's context on tool discovery.
    # Details belong in the README, not here.
    description=(
        "Return a YouTube transcript as Markdown with video metadata. "
        "include_timestamps=true prefixes each line with [MM:SS]. "
        "start/end (seconds or MM:SS / HH:MM:SS) return only that part."
    ),
    annotations=ToolAnnotations(
        title="Get YouTube Transcript",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def youtube_get_transcript(
    url: str,
    include_timestamps: bool = False,
    start: str = "",
    end: str = "",
) -> str:
    """Return transcript Markdown for a YouTube URL or video ID."""
    url = url.strip().strip("<>")
    try:
        video_id = _extract_video_id(url)
        start_seconds = _parse_timestamp(start) if start else 0.0
        end_seconds = _parse_timestamp(end) if end else math.inf
    except ValueError as e:
        return str(e)
    if start_seconds >= end_seconds:
        return f"Invalid range: start {start!r} must be before end {end!r}."

    metadata = _get_metadata(video_id)
    original_language = metadata.get("original_language", "")

    # Check cache before fetching from YouTube
    cached_entry = _load_transcript(video_id)
    fetched = None
    if cached_entry is None or _is_stale_dub(cached_entry, original_language):
        try:
            fetched = _get_transcript(video_id, DEFAULT_LANGUAGES, original_language)
            _save_transcript(video_id, fetched)
        except Exception as e:
            # A dub already on disk still beats an error.
            if cached_entry is None:
                return (
                    f"Error: Could not retrieve transcript for video {video_id}.\n"
                    f"{e}\n\n"
                    "Possible causes:\n"
                    "  - The video has no captions/subtitles\n"
                    "  - The video is private or age-restricted\n"
                    "  - Captions exist but could not be fetched"
                )

    if fetched is not None:
        transcript_info = fetched
        was_cached = False
        cached_at = ""
    else:
        assert cached_entry is not None
        transcript_info = {
            "entries": cached_entry["entries"],
            "language": cached_entry["language"],
            "source": cached_entry["source"],
        }
        was_cached = True
        cached_at = cached_entry["cached_at"]

    transcript_file = _write_video_md(video_id, metadata, transcript_info)

    entries = transcript_info["entries"]
    if start or end:
        entries = _select_range(entries, start_seconds, end_seconds)
        until = _format_exact_timestamp(end_seconds) if end else "end"
        transcript_info = {
            **transcript_info,
            "range": f"{_format_exact_timestamp(start_seconds)} - {until}",
        }
        # Whoever asks for a part has seen these, and they can take thousands of
        # characters.
        metadata = {**metadata, "chapters": [], "description": ""}

    return _build_limited_output(
        metadata,
        entries,
        transcript_info,
        video_id,
        include_timestamps=include_timestamps,
        cached=was_cached,
        cached_at=cached_at,
        transcript_file=transcript_file,
        end=end_seconds,
    )


@mcp.tool(
    name="youtube_get_video_info",
    description="Return YouTube video metadata as JSON without fetching subtitles.",
    annotations=ToolAnnotations(
        title="Get YouTube Video Info",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def youtube_get_video_info(url: str) -> str:
    """Return video metadata JSON for a YouTube URL or video ID."""
    url = url.strip().strip("<>")
    try:
        video_id = _extract_video_id(url)
    except ValueError as e:
        return str(e)
    metadata = _get_metadata(video_id)
    return json.dumps(metadata, ensure_ascii=False, indent=2)


@mcp.tool(
    name="youtube_get_frame",
    # Keep this short: it is copied into the client's context on tool discovery.
    description=(
        "Return one video frame at a timestamp as an image. "
        "timestamp accepts seconds or MM:SS / HH:MM:SS. "
        "Slides/code/charts aren't in the transcript: grab a frame when it "
        "references on-screen content, or when asked to capture what's shown."
    ),
    annotations=ToolAnnotations(
        title="Get YouTube Frame",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
    # Image has no pydantic schema, so an output schema cannot be built for the
    # Image | str return that keeps errors as text like the other tools.
    structured_output=False,
)
async def youtube_get_frame(url: str, timestamp: str) -> list | str:
    """Return a single JPEG frame from a YouTube video at the given timestamp."""
    url = url.strip().strip("<>")
    try:
        video_id = _extract_video_id(url)
    except ValueError as e:
        return str(e)

    try:
        seconds = _parse_timestamp(timestamp)
    except ValueError as e:
        return str(e)

    try:
        path = _frame_path(video_id, seconds)
        if path.exists():
            data = path.read_bytes()
        else:
            # In a thread, as it takes seconds: other calls keep working meanwhile.
            data = await asyncio.get_running_loop().run_in_executor(
                _frame_pool, _extract_and_save, video_id, seconds, path
            )
        return [Image(data=data, format="jpeg"), f"Frame saved to: {path}"]
    except subprocess.TimeoutExpired:
        return f"Timed out fetching a frame for video {video_id}."
    except Exception as e:
        return (
            f"Error: Could not extract a frame for video {video_id} "
            f"at {timestamp}.\n{e}"
        )


@mcp.tool(
    name="youtube_ask",
    # Keep this short: it is copied into the client's context on tool discovery.
    description=(
        "Have Gemini watch a YouTube video and answer a question about it, when "
        "captions and frames are not enough, such as for motion or on-screen text "
        "that frames can miss. start/end (seconds or MM:SS / HH:MM:SS, both needed) "
        "limit it to a clip of up to 10 minutes. Omit question for an overview, only "
        "when the user asks for one. Costs money, but the tool enforces the user's "
        "limit, so ask as fully as the task needs. Never put personal information or "
        "secrets in question."
    ),
    annotations=ToolAnnotations(
        title="Ask About YouTube Video",
        readOnlyHint=False,  # it spends money
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    ),
)
async def youtube_ask(
    url: str, question: str = "", start: str = "", end: str = ""
) -> str:
    """Return Gemini's answer about a YouTube video, or an overview of it."""
    url = url.strip().strip("<>")
    question = question.strip()
    clip = None
    try:
        video_id = _extract_video_id(url)
        if start or end:
            if not (question and start and end):
                return "A range needs a question and both start and end."
            clip = (_parse_timestamp(start), _parse_timestamp(end))
    except ValueError as e:
        return str(e)
    if clip and clip[0] >= clip[1]:
        return f"Invalid range: start {start!r} must be before end {end!r}."

    try:
        # In a thread, because it waits: other tools keep working meanwhile, and a
        # client that gives up does not stop it from saving the receipt.
        return await asyncio.to_thread(
            gemini_ask.ask, video_id, _get_cache_dir(), question, clip
        )
    except gemini_ask.AskError as e:
        return str(e)
    except Exception as e:
        return f"Error: Could not ask Gemini about video {video_id}.\n{e}"


if __name__ == "__main__":
    mcp.run()  # stdio
