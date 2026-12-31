# Khoj (`--profile khoj`)

Personal AI search, RAG, and chat backed by an isolated `pgvector` database (`khoj-internal`, `internal: true`), wired to the loopback Model Router (`ROUTER_DOCKER_URL/v1`) and SearXNG (`http://searxng:8080` via `KHOJ_SEARXNG_URL`).

- **URL:** `http://127.0.0.1:42110` (loopback-only)
- **Health endpoint:** `http://127.0.0.1:42110/api/health`

## Setup

1. Set `ROUTER_DOCKER_URL`, `ROUTER_API_KEY`, `KHOJ_POSTGRES_PASSWORD`, `KHOJ_ADMIN_EMAIL`, `KHOJ_ADMIN_PASSWORD`, and `KHOJ_DJANGO_SECRET_KEY` in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. Start the profile (pair with `--profile searxng` for web search):
   ```bash
   ./scripts/install/apps.sh --profile khoj
   ```
3. In the Khoj admin panel, select `chat-default`, `embeddings`, and `rerank` served via `OPENAI_BASE_URL` / `OPENAI_API_BASE`.
4. `KHOJ_NO_HTTPS: "True"` disables HTTPS redirect and secure cookie flags for plain loopback HTTP; remove it (or set `"False"`) if ever fronting Khoj with Tailscale Serve HTTPS.
