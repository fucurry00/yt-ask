# Gemini API key security model

`yt-ask` runs as a local MCP server on a personal single-user macOS machine. We store the Gemini API key in the macOS Keychain with `-T ""` (no pre-authorized apps), read it once per server process into memory, bound spend with a local daily limit (default `$1.00`), strip Gemini/Google API key variables from third-party subprocesses (`yt-dlp`, `ffmpeg`), and block questions over 2,000 characters or containing API keys before calling Google.

## Considered Options

- **Plaintext `.env` or MCP client `env` config:** Rejected as the primary macOS path because plaintext keys remain on disk, risk accidental commits, and are inherited by child processes.
- **macOS Keychain without `-T ""`:** Rejected because the `security` binary becomes pre-authorized by default, letting any process under the same user read the key silently while the keychain is unlocked.
- **Daily limit only in each MCP client's `env` config:** Rejected because spending is counted once for all clients, while each client would carry its own limit. The limit is `daily_limit_usd` in a git-ignored `config.toml` next to `server.py`; `GEMINI_DAILY_LIMIT_USD` still overrides it. The file may hold nothing else, so that no key is kept there.
- **Reading the keychain on every `youtube_ask` call:** Rejected because `-T ""` then triggers a macOS login password prompt on every question and every polling retry.

## Consequences

- **In scope (defended):** Plaintext leakage to git, `.transcript_cache/`, stdio/logs, tracebacks (`__context__`), or `yt-dlp`/`ffmpeg` child processes; silent reads by unrelated local processes; accidental runaway or duplicate billing; and prompt-injection exfiltration of keys or large documents via `youtube_ask`.
- **Out of scope (explicitly accepted):** Full compromise of the logged-in macOS user (e.g., malware reading the running MCP server's process memory) and multi-user shared server environments. We also do not mutate `os.environ` around `imageio_ffmpeg.get_ffmpeg_exe()` (which runs `ffmpeg -version` once per process against the trusted binary with no external URLs) to avoid multi-threaded races with `gemini_key.py`; under macOS Keychain usage, `GEMINI_API_KEY` is not in the process environment anyway.
- After granting macOS keychain access once, that server process can send paid requests without another dialog until it restarts or receives a `401` (bounded by the daily cost limit). Key rotation requires deleting and re-registering the keychain item and restarting running MCP servers.
- The limit is read before each new question, so an agent that can edit files can raise it at once. The error only says that the user alone may change it, which does not stop it. Google's monthly spending cap, set outside this machine, remains the backstop.
