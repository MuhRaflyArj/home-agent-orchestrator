# Dify (`--profile dify`)

Visual LLM workflow and agent app builder backed by isolated PostgreSQL and Redis (`dify-internal`, `internal: true`) plus `dify-plugin-daemon` for Dify 1.x model/tool plugins.

- **URL:** `http://127.0.0.1:8081` (loopback-only via `dify-nginx`)
- **Health endpoint:** `http://127.0.0.1:8081/health`
- **Vector store:** defaults to `qdrant` (`http://qdrant:6333`). Because `settings.example.yaml` keeps `qdrant: false` by default, pass `--profile qdrant` (or enable `apps.qdrant: true` / override `DIFY_VECTOR_STORE`).

## Setup

1. Set `DIFY_SECRET_KEY`, `DIFY_DB_PASSWORD`, `DIFY_PLUGIN_DAEMON_KEY`, `DIFY_PLUGIN_INNER_API_KEY` (and `QDRANT_API_KEY` if using Qdrant) in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. Start the profile:
   ```bash
   ./scripts/install/apps.sh --profile dify --profile qdrant
   ```
3. Complete `/install` immediately to claim the admin account (`ALLOW_REGISTER` and `ALLOW_CREATE_WORKSPACE` default to `false`).
4. Install the OpenAI-API-compatible model plugin and point it at `<ROUTER_DOCKER_URL>/v1` with `ROUTER_API_KEY` for `chat-default`, `embeddings`, `rerank`, `tts`, `stt`, and `image`.
5. Add Firecrawl as a tool using `http://firecrawl-api:3002` when `--profile firecrawl` is running.

## Security & Egress Note

No separate Squid SSRF proxy is bundled in this profile. Because `dify-api`, `dify-worker`, and `dify-plugin-daemon` attach to `hao-apps`, restrict host egress via firewall rules against RFC1918 LAN ranges, link-local metadata (`169.254.169.254`), and tailnet ranges (`100.64.0.0/10`) except your configured `ROUTER_DOCKER_URL` host:port.
