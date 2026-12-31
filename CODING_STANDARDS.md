# Coding Standards

Judgement rules for code and reviews in `yt-ask`. Mechanical formatting, linting, and type checks live in `pyproject.toml`, `.pre-commit-config.yaml`, and `.github/workflows/ci.yml`.

## Testing

### Test only at agreed public seams

- **`server.py`**: exercise behavior through the public MCP tools (`youtube_get_transcript`, `youtube_get_video_info`, `youtube_get_frame`, `youtube_ask`) and `server.mcp.list_tools()`. A test tied to a private `server._*` helper breaks on refactors that change no behavior; that goes for mocking one too, which `ruff` misses because `patch` takes its name as a string.
- **`gemini_ask.py`**: exercise behavior through `youtube_ask` (call `gemini_ask.ask()` directly only when inspecting `AskError` exception chains such as `__context__`).
- **`gemini_key.py`**: exercise behavior through `get_gemini_api_key()` and `forget_gemini_api_key()`.
- **`scripts/check_secrets.py`**: exercise behavior through `scan_paths()`, `scan_git_range()`, and `main()`.
- **`scripts/costs.py`**: exercise behavior through `main()`, on a log that `youtube_ask` wrote or a damaged one.

### Mock only at external system boundaries

- Replace only OS, network, clock, and filesystem boundaries (`subprocess.run`, `YouTubeTranscriptApi.list`, `httpx2.HTTPTransport.handle_request`, `sleep`, `monotonic`, `date`, `datetime`, `os.environ`, `sys.platform`, and `importlib.util.find_spec("yt_dlp")`).
- Narrow module-constant overrides (e.g., `MAX_QUESTION_CHARS`) are acceptable only when simulating legacy cache state that would otherwise require duplicating internal cache-key hashing. The one other exception is `gemini_ask.CONFIG_PATH`, a filesystem boundary that tests replace to stay isolated (see below).
- Pass real library objects across boundaries where available (e.g., `youtube_transcript_api.TranscriptList`) rather than hand-rolled stand-ins.
- Keep `server.py` free of speculative dependency-injection wrappers while external commands remain small (`yt-dlp` and `ffmpeg`); revisit only if external callers grow hard to manage.

### Keep tests isolated and offline

- Bind `CACHE_DIR` to a per-test `tempfile.TemporaryDirectory()` in every test that touches `server.py` so `.transcript_cache/` stays clean.
- Point `gemini_ask.CONFIG_PATH` at a file in that directory in every test that can send a question, so the developer's own `config.toml` changes no result. A child process gets `GEMINI_DAILY_LIMIT_USD` instead. CI runs the tests beside a broken `config.toml` to catch one that reads it.
- Clear saved files between `subTest` rounds that share that directory (e.g., `clear_saved()`), so no round passes on an earlier one's answer, and guard state that a test double shares between threads with a lock (e.g., `threading.Lock`).
- Keep `tests/` strictly offline and deterministic. Run real YouTube verification manually on a local machine via `uv run python scripts/smoke_live.py` after `yt-dlp` upgrades or YouTube-facing changes (excluded from CI because cloud IPs face YouTube blocks).

### Assert observable behavior and key actionable phrases

- Assert user-facing outcomes and short actionable keywords in error strings (e.g., `"Invalid timestamp"`, `"打ち切りました"`), rather than full prose equality or internal dict fields.

## MCP tool descriptions

- Keep `@mcp.tool(description=...)` short (what it returns and what its parameters mean); place examples, truncation rules, and fallback details in `README.md`.

## Security (API keys and secrets)

- Follow `docs/adr/0001-gemini-api-key-security-model.md` for the threat model and accepted boundaries.
- Keep API keys out of disk files (`.transcript_cache/`, repo files), `stdout`/`stderr`, logs, exception chains (`__context__`), and third-party child process environments (`yt-dlp`, `ffmpeg`).
- Raise `GeminiKeyError` / `AskError` outside `except` blocks when catching errors that may carry credentials or raw subprocess/HTTP output, and redact active keys before returning error strings.
- Treat all text that the user puts in a settings file or environment variable as a possible secret, unknown setting names included. An error about a wrong setting names only the file or variable and what is allowed there.
- Verify external provider credential formats against current primary documentation before adding or changing secret-matching regexes, and keep `gemini_ask.py` and `scripts/check_secrets.py` synchronized.
- Run `youtube_ask` pre-send input guards (secret patterns, active key, length cap) only for new sends—after checking saved answers and existing receipts—so already-paid work can always be collected.
- In verification scripts (e.g., `scripts/verify_gemini_security.sh`), assert the specific expected denial reason or operator confirmation rather than broad exception classes or silent success.
