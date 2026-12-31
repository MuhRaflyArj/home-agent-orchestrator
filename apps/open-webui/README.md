# Open WebUI (`--profile open-webui`)

Primary web chat, voice (STT/TTS), image generation, and document RAG interface wired to the loopback Model Router (`ROUTER_DOCKER_URL/v1`) and SearXNG (`http://searxng:8080`).

- **URL:** `http://127.0.0.1:3000` (loopback-only)
- **Health endpoint:** `http://127.0.0.1:3000/health`
- **Router profiles used:** `chat-default` (and any listed `/v1/models` profile), `embeddings`, `stt`, `tts`, `image`

## Setup

1. Set `ROUTER_DOCKER_URL`, `ROUTER_API_KEY`, and `OPEN_WEBUI_SECRET_KEY` in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. For first-time setup only, set `OPEN_WEBUI_ENABLE_SIGNUP=true` in `.env`, then start with:
   ```bash
   ./scripts/install/apps.sh --profile open-webui
   ```
   Pair with `--profile searxng` for web search.
3. Immediately after creating your admin account, set `OPEN_WEBUI_ENABLE_SIGNUP=false` in `.env` and restart the profile so signup stays closed by default.
