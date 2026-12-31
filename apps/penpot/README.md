# Penpot + MCP (`--profile penpot`)

Self-hosted UI/UX design and prototyping suite with companion Penpot MCP server.

- **UI URL:** `http://127.0.0.1:9001` (loopback-only; Postgres, Valkey, backend, and exporter stay on `penpot-internal`, `internal: true`)
- **MCP Streamable HTTP:** `http://127.0.0.1:4401/mcp` (isolated on its own `penpot-mcp` bridge network off `hao-apps`; plugin manifest on `http://127.0.0.1:4400/manifest.json`, browser WebSocket bridge on `127.0.0.1:4402`)

## Setup

1. Set `PENPOT_SECRET_KEY` and `PENPOT_POSTGRES_PASSWORD` in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. Registration defaults closed (`disable-registration`), with `disable-email-verification` and `disable-secure-session-cookies` enabled for plain loopback HTTP without SMTP. For first-time setup only, swap `disable-registration` to `enable-registration` in `.env`, start the stack:
   ```bash
   ./scripts/install/apps.sh --profile penpot
   ```
   create your account, then restore `disable-registration` and restart the profile.
3. Open your Penpot file, load the MCP plugin from `http://127.0.0.1:4400/manifest.json`, and click connect.
4. `penpot-mcp` runs with `PENPOT_MCP_REMOTE_MODE=true` so containerized MCP calls cannot read/write arbitrary filesystem paths. When `apps.penpot: true`, `uv run hao sync-configs` registers `http://127.0.0.1:4401/mcp` in Hermes Agent and OpenCode.
5. Note: `sebathi/penpot-mcp-docker:latest` is a community-maintained container build; pin a verified tag/digest for production use or run the official `penpot/penpot-mcp` server on host Node 22 and override `penpot-mcp` locally.
