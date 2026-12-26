"""Ask Gemini about a video from the terminal, as youtube_ask does. Costs money.

    uv run python scripts/ask.py URL_OR_VIDEO_ID ["question"] [--start 10 --end 20]

Without a question it makes an overview. Answers and costs go where the MCP server
keeps them, so the same question is not billed twice and the daily limit applies.
"""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask Gemini about a YouTube video.")
    parser.add_argument("target", help="YouTube URL or 11-character video ID")
    parser.add_argument("question", nargs="?", default="")
    parser.add_argument("--start", default="")
    parser.add_argument("--end", default="")
    args = parser.parse_args()
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # one line per poll
    output = asyncio.run(
        server.youtube_ask(args.target, args.question, args.start, args.end)
    )
    print(output)
    # Only an answer starts with a heading; the rest is an error or "still working".
    sys.exit(0 if output.startswith("# ") else 1)


if __name__ == "__main__":
    main()
