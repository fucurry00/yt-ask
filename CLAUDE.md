# yt-ask

- **Writing or reviewing code/tests**: read `CODING_STANDARDS.md` for public-seam testing rules, boundary-only mocks, cache isolation, security rules, and MCP tool description constraints.
- **Changing API key handling or `youtube_ask` security boundaries**: read `docs/adr/0001-gemini-api-key-security-model.md` first.
- **Writing `README.md`, tool descriptions, or PR text**: use the terms in `GLOSSARY.md`, and none it lists under `_Avoid_`.
- **Opening a PR that changes `.py` or `.sh` files**: first have two fresh subagents review `git diff --merge-base main` and any untracked files, one against `CODING_STANDARDS.md` and one against what the user asked for, and settle what they find.
- **Upgrading `yt-dlp` or changing YouTube-facing behavior**: verify against a real video locally with `uv run python scripts/smoke_live.py` (manual local check only; excluded from CI).
- **First-time setup, dependencies, or before committing**: run `uv run pre-commit install` once (or `uv run pre-commit run --all-files`), and read `README.md` (`## 開発`) for the `uv`-only policy (`yt-dlp[default,deno]`, `imageio-ffmpeg`).
