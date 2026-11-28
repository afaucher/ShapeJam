# Notes for Claude working in this repo

- `app/plane-sketch.html` is one self-contained page (three.js from a CDN, no build step). It is also published as a claude.ai artifact, so it must keep working inside the artifact sandbox: claude.ai capabilities are reached through `window.claude.use(...)` and may be `null`.
- `bridge/server.py` is the desktop bridge (standard library only). `bridge/connector.py` is the internet-facing ShapeJam connector: OAuth 2.1 + PKCE with an approval code shown only on the PC's console, MCP over Streamable HTTP (JSON responses), bound to 127.0.0.1. Read `docs/security.md` before changing it.
- Desktop tools live in `bridge/tools/*.py` (or `command_tools` in `bridge.json`). Every tool input must have a tight schema: `validate_args` in `server.py` enforces it before a tool runs.
- Never commit `bridge/bridge.json`, anything under `bridge/data/`, tunnel addresses, tailnet names, tokens, approval codes, user names or local paths. Check `git status` and `git diff --cached` before every commit.
- Don't loosen the connector's protections (approval code, redirect allowlist, 127.0.0.1 binding, address check, tool allowlist, input checks) to make something work; raise it with the user instead.
- `app/plane-sketch.html` mirrors the published claude.ai artifact and is synced to `main` directly. Bridge and connector changes go on a branch with a pull request against `main`.
