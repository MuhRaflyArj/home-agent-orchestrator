# Hermes Agent Setup

Generate `~/.hermes/config.yaml` and `~/.hermes/.env` (`0600`) from `settings.yaml` so Hermes Agent routes model calls through the loopback Model Router (`127.0.0.1:4000`).

## Sync Config

Preview without writing files (requires `clients.hermes: true` in your `settings.yaml`; running against unmodified `settings.example.yaml` prints `No enabled clients to sync.`):

```bash
./scripts/install/clients.sh --settings settings.yaml --client hermes --dry-run
```

Apply idempotently (reads `ROUTER_API_KEY` from `.env`):

```bash
./scripts/install/clients.sh --client hermes
```

(Or run `uv run hao sync-configs --client hermes` directly.)

## Generated Files

- `~/.hermes/config.yaml` — Sets `model.provider: custom`, `model.base_url` to `http://127.0.0.1:4000/v1`, `model.default` to `chat-default` (falling back to `code-worker`), and `model.key_env: OPENAI_API_KEY`. Existing user keys outside the managed sections are preserved.
- `~/.hermes/.env` (`0600`) — Updates `ROUTER_URL`, `OPENAI_BASE_URL`, and `OPENAI_API_KEY` (set to `ROUTER_API_KEY`) while preserving existing lines and comments.

## Managed MCP Servers

`hao sync-configs` manages these entries under `mcp_servers`:

- `home-agent-orchestrator` — Always configured via stdio (`uv --directory <repo> run --locked hao mcp --transport stdio`).
- `firecrawl` — Added when `apps.firecrawl: true` (`npx -y firecrawl-mcp` with `FIRECRAWL_API_URL=http://127.0.0.1:3002`).
- `penpot` — Added when `apps.penpot: true` (`url: http://127.0.0.1:4401/mcp`).

Disabling `firecrawl` or `penpot` in `settings.yaml` removes only that managed entry on the next sync.

## Switching Profiles

Edit `model.default` in `~/.hermes/config.yaml` (or pass the model flag in Hermes) to any chat profile exposed by the router, such as `chat-default`, `code-worker`, or `supervisor`.
