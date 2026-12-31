# Dify (`--profile dify`)

Visual LLM workflow and agent app builder backed by isolated PostgreSQL and Redis (`dify-internal`, `internal: true`).

- **URL:** `http://127.0.0.1:8081` (loopback-only via `dify-nginx`)
- **Vector store:** defaults to `qdrant` (`http://qdrant:6333`); pair with `--profile qdrant` and set `QDRANT_API_KEY`, or override `DIFY_VECTOR_STORE`.

## Setup

1. Set `DIFY_SECRET_KEY` and `DIFY_DB_PASSWORD` (and `QDRANT_API_KEY` if using Qdrant) in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. Start the profile:
   ```bash
   ./scripts/install/apps.sh --profile dify --profile qdrant
   ```
3. In the Dify UI (**Settings -> Model Provider -> OpenAI-API-compatible**), point the base URL at `<ROUTER_DOCKER_URL>/v1` with `ROUTER_API_KEY` for `chat-default`, `embeddings`, `rerank`, `tts`, `stt`, and `image`.
4. Add Firecrawl as a tool using `http://firecrawl-api:3002` when `--profile firecrawl` is running.
