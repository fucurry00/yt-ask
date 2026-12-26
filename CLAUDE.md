# yt-ask

- **Writing or reviewing code/tests**: read `CODING_STANDARDS.md` for public-seam testing rules, boundary-only mocks, cache isolation, security rules, and MCP tool description constraints.
- **Changing API key handling or `youtube_ask` security boundaries**: read `docs/adr/0001-gemini-api-key-security-model.md` first.
- **Upgrading `yt-dlp` or changing YouTube-facing behavior**: verify against a real video locally with `uv run python scripts/smoke_live.py` (manual local check only; excluded from CI).
- **Dependency and tool choices**: read the `## 開発` section of `README.md` (`uv`-only policy, `yt-dlp[default,deno]`, `imageio-ffmpeg`).
