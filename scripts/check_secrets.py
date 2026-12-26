"""Lightweight secret scanner for git-tracked files (stdlib only).

Runs in pre-commit and CI to stop accidental commits of API keys, private keys,
or dotenv files to a public repository. Never prints matched secret values.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_-]{30,}")),
    (
        "Private key block",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
)

FORBIDDEN_ENV_RE = re.compile(r"(^|/)\.env(\..+)?$")
ALLOWED_ENV_NAMES = frozenset({".env.example"})


def _tracked_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        capture_output=True,
        check=True,
    )
    raw = result.stdout.decode("utf-8", errors="surrogateescape")
    return [Path(p) for p in raw.split("\0") if p]


def scan_paths(paths: list[Path]) -> list[str]:
    findings: list[str] = []
    for path in paths:
        posix = path.as_posix()
        if FORBIDDEN_ENV_RE.search(posix) and path.name not in ALLOWED_ENV_NAMES:
            findings.append(f"{posix}: tracked dotenv file is not allowed")
            continue
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pattern in PATTERNS:
                if pattern.search(line):
                    findings.append(f"{posix}:{lineno}: potential {label}")
    return findings


def main(argv: list[str]) -> int:
    paths = [Path(arg) for arg in argv] if argv else _tracked_files()
    findings = scan_paths(paths)
    if findings:
        print("Secret scan failed (matched values are omitted):", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
