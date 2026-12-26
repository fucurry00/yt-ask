"""Lightweight secret scanner for git-tracked files (stdlib only).

Runs in pre-commit and CI to stop accidental commits of API keys, private keys,
or dotenv files to a public repository. Never prints matched secret values.
"""

from __future__ import annotations

import argparse
import re
import stat
import subprocess
import sys
from pathlib import Path

# Keep Google API key prefixes (AIza, AQ.) in sync with gemini_ask.py.
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_-]{30,}")),
    ("Google AI Studio auth key", re.compile(r"AQ\.[0-9A-Za-z_-]{30,}")),
    (
        "Private key block",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
)

FORBIDDEN_ENV_RE = re.compile(r"(^|/)(\.env(\..+)?|[^/]+\.env)$")
ALLOWED_ENV_NAMES = frozenset({".env.example"})


def _tracked_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        capture_output=True,
        check=True,
    )
    raw = result.stdout.decode("utf-8", errors="surrogateescape")
    return [Path(p) for p in raw.split("\0") if p]


def _decode_variants(data: bytes) -> list[str]:
    variants = [data.decode("utf-8", errors="replace")]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        variants.append(data.decode("utf-16", errors="replace"))
    elif b"\x00" in data:
        variants.append(data.decode("utf-16-le", errors="replace"))
        variants.append(data.decode("utf-16-be", errors="replace"))
    return variants


def _matching_labels(line: str) -> list[str]:
    return [label for label, pattern in PATTERNS if pattern.search(line)]


def _is_forbidden_env(posix: str) -> bool:
    name = posix.rsplit("/", 1)[-1]
    return bool(FORBIDDEN_ENV_RE.search(posix)) and name not in ALLOWED_ENV_NAMES


def scan_paths(paths: list[Path]) -> list[str]:
    findings: list[str] = []
    for path in paths:
        posix = path.as_posix()
        if _is_forbidden_env(posix):
            findings.append(f"{posix}: tracked dotenv file is not allowed")
            continue
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            findings.append(f"{posix}: could not read file ({exc})")
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            findings.append(f"{posix}: could not read file ({exc})")
            continue
        seen: set[tuple[int, str]] = set()
        for text in _decode_variants(data):
            for lineno, line in enumerate(text.splitlines(), start=1):
                for label in _matching_labels(line):
                    if (lineno, label) not in seen:
                        seen.add((lineno, label))
                        findings.append(f"{posix}:{lineno}: potential {label}")
    return findings


def scan_git_range(rev_range: str) -> list[str]:
    findings: list[str] = []
    seen: set[tuple[str, str, str]] = set()

    names = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "log",
            "-m",
            "--diff-filter=ACMR",
            "--name-only",
            "--pretty=format:COMMIT:%H",
            rev_range,
        ],
        capture_output=True,
        check=True,
    )
    commit = ""
    for line in names.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("COMMIT:"):
            commit = line.removeprefix("COMMIT:")
        elif line and _is_forbidden_env(line):
            key = (commit, line, "dotenv")
            if key not in seen:
                seen.add(key)
                findings.append(
                    f"{commit[:7]}:{line}: committed dotenv file is not allowed"
                )

    patch = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "log",
            "-m",
            "-p",
            "--text",
            "--no-color",
            "--unified=0",
            "--diff-filter=ACMR",
            "--pretty=format:COMMIT:%H",
            rev_range,
        ],
        capture_output=True,
        check=True,
    )
    commit = ""
    current_file = "<unknown>"
    in_hunk = False
    for raw_line in patch.stdout.split(b"\n"):
        if raw_line.startswith(b"COMMIT:"):
            commit = raw_line[len(b"COMMIT:") :].decode("ascii", errors="replace")
            current_file = "<unknown>"
            in_hunk = False
        elif raw_line.startswith(b"diff --git "):
            in_hunk = False
        elif not in_hunk and raw_line.startswith(b"+++ b/"):
            current_file = raw_line[len(b"+++ b/") :].decode("utf-8", errors="replace")
        elif raw_line.startswith(b"@@ "):
            in_hunk = True
        elif in_hunk and raw_line.startswith(b"+"):
            payload = raw_line[1:]
            candidates = [payload.decode("utf-8", errors="replace")]
            if b"\x00" in payload:
                candidates.append(
                    payload.replace(b"\x00", b"").decode("utf-8", errors="replace")
                )
            for candidate in candidates:
                for label in _matching_labels(candidate):
                    key = (commit, current_file, label)
                    if key not in seen:
                        seen.add(key)
                        findings.append(
                            f"{commit[:7]}:{current_file}: potential {label}"
                        )
    return findings


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Scan files or commits for secrets.")
    parser.add_argument(
        "--git-range",
        help="Git revision range (e.g. BASE..HEAD) to scan for added secrets/files.",
    )
    parser.add_argument("paths", nargs="*", help="Specific file paths to scan.")
    args = parser.parse_args(argv)

    findings: list[str] = []
    if args.git_range:
        findings.extend(scan_git_range(args.git_range))
    if args.paths:
        findings.extend(scan_paths([Path(arg) for arg in args.paths]))
    elif not args.git_range:
        findings.extend(scan_paths(_tracked_files()))

    if findings:
        print("Secret scan failed (matched values are omitted):", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
