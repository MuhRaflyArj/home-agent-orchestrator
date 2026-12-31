# Firecrawl + MCP (`--profile firecrawl`)

Self-hosted web crawling, scraping, and clean Markdown/structured extraction API paired with SearXNG (`http://searxng:8080`) and the loopback Model Router (`ROUTER_DOCKER_URL/v1`).

- **API URL:** `http://127.0.0.1:3002` (loopback-only; internal Redis, RabbitMQ, PostgreSQL, and Playwright publish zero host ports)
- **Internal Docker URL:** `http://firecrawl-api:3002`
- **Readiness endpoint:** `http://127.0.0.1:3002/v0/health/readiness`

## Setup

1. Set `ROUTER_DOCKER_URL`, `ROUTER_API_KEY`, and a strong `FIRECRAWL_POSTGRES_PASSWORD` in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. Start the profile (pair with `--profile searxng` for search):
   ```bash
   ./scripts/install/apps.sh --profile firecrawl
   ```
3. Smoke test a scrape:
   ```bash
   curl -fsS http://127.0.0.1:3002/v2/scrape \
     -H "Content-Type: application/json" \
     -d '{"url":"https://example.com","formats":["markdown"]}'
   ```

## Security Note

`USE_DB_AUTHENTICATION` is `false` for trusted loopback usage (`127.0.0.1:3002`). Place an authenticating reverse proxy (for example Tailscale Serve with ACLs or Caddy auth) in front before exposing Firecrawl outside this host.

## Firecrawl MCP Wiring

When `apps.firecrawl: true` in `settings.yaml`, `uv run hao sync-configs` registers `firecrawl` automatically in Hermes Agent and OpenCode using:

```json
{
  "command": "npx",
  "args": ["-y", "firecrawl-mcp"],
  "env": {
    "FIRECRAWL_API_URL": "http://127.0.0.1:3002"
  }
}
```
