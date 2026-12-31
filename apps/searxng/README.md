# SearXNG (`--profile searxng`)

Private, keyless metasearch engine with JSON API enabled for Open WebUI, Firecrawl, Khoj, Dify, and host agents.

- **URL:** `http://127.0.0.1:8888` (loopback-only)
- **Internal Docker URL:** `http://searxng:8080`
- **Health endpoint:** `http://127.0.0.1:8888/healthz`

## Setup

1. Set `SEARXNG_SECRET` in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. Start the profile:
   ```bash
   ./scripts/install/apps.sh --profile searxng
   ```
3. [`settings.yml`](settings.yml) enables `json` search output and disables rate limiting for private loopback/bridge usage. Re-enable `server.limiter: true` if exposing beyond your private network.
