# Paperclip (`--profile paperclip`)

Multi-agent organization and task orchestration UI backed by an isolated PostgreSQL 17 database (`paperclip-internal`, `internal: true`), wired to the loopback Model Router (`ROUTER_DOCKER_URL/v1`).

- **URL:** `http://127.0.0.1:3100` (loopback-only)
- **Health endpoint:** `http://127.0.0.1:3100/api/health`

## Setup

1. Set `ROUTER_DOCKER_URL`, `ROUTER_API_KEY`, `PAPERCLIP_POSTGRES_PASSWORD` (hex-only recommended for `DATABASE_URL`), and `PAPERCLIP_BETTER_AUTH_SECRET` in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. Start the profile:
   ```bash
   ./scripts/install/apps.sh --profile paperclip
   ```
3. Bootstrap the first admin user inside the container (`docker exec -it <paperclip-container> pnpm paperclipai auth bootstrap-ceo`).
