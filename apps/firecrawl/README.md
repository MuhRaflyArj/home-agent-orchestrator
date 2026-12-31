# Firecrawl + MCP (`--profile firecrawl`)

Self-hosted web crawling, scraping, and clean Markdown/structured extraction API paired with SearXNG (`http://searxng:8080`) and the loopback Model Router (`ROUTER_DOCKER_URL/v1`).

- **API URL:** `http://127.0.0.1:3002` (loopback-only; Redis, RabbitMQ, and NuQ PostgreSQL sit on an isolated `internal: true` network, and Playwright sits on a dedicated bridge network shared only with `firecrawl-api`)
- **Internal Docker URL:** `http://firecrawl-api:3002`
- **Readiness endpoint:** `http://127.0.0.1:3002/health/readiness`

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

## Security & Egress Notes

- Self-hosted Firecrawl does not enforce API authentication by default. Host publishing is bound strictly to `127.0.0.1:3002`, though other containers attached to `hao-apps` can reach `http://firecrawl-api:3002`. Place an authenticating reverse proxy before exposing Firecrawl outside this host.
- Because `firecrawl-api` holds `OPENAI_API_KEY` (`ROUTER_API_KEY`) and drives headless browsing via `firecrawl-playwright`, configure host firewall egress rules to block RFC1918 LAN ranges, link-local metadata (`169.254.169.254`), and tailnet ranges (`100.64.0.0/10`) from those containers except the configured `ROUTER_DOCKER_URL` host:port.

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
