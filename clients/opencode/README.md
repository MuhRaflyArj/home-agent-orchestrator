# OpenCode Setup

Generate `~/.config/opencode/opencode.json` from `settings.yaml` so OpenCode uses the loopback Model Router (`127.0.0.1:4000`) and exposes managed MCP servers.

## Sync Config

Preview without writing files (requires `clients.opencode: true` in your `settings.yaml`; running against unmodified `settings.example.yaml` prints `No enabled clients to sync.`):

```bash
./scripts/install/clients.sh --settings settings.yaml --client opencode --dry-run
```

Apply idempotently:

```bash
./scripts/install/clients.sh --client opencode
```

(Or run `uv run hao sync-configs --client opencode` directly.)

## Generated File

`~/.config/opencode/opencode.json` sets:

- `provider.hao` — `@ai-sdk/openai-compatible` provider pointing at `http://127.0.0.1:4000/v1` with `apiKey` referencing `{env:ROUTER_API_KEY}` (no secret is written to JSON).
- `provider.hao.models` — All model-backed chat profiles from `settings.yaml` (non-chat profiles such as `embeddings`, `rerank`, `tts`, `stt`, `image`, and `decision-gate` are omitted).
- `model` — Defaults to `hao/code-worker` (falling back to `hao/chat-default`).
- `small_model` — Set to `hao/chat-default` when both `code-worker` and `chat-default` exist.

Make sure `ROUTER_API_KEY` is exported in your shell before running `opencode`. Existing providers and MCP entries outside the managed keys are preserved.

## Managed MCP Servers

`hao sync-configs` manages these entries under `mcp`:

- `home-agent-orchestrator` — Local stdio MCP server (`uv --directory <repo> run --locked hao mcp --transport stdio`).
- `firecrawl` — Added when `apps.firecrawl: true` (`type: local`, `npx -y firecrawl-mcp`, `environment.FIRECRAWL_API_URL=http://127.0.0.1:3002`).
- `penpot` — Added when `apps.penpot: true` (`type: remote`, `url: http://127.0.0.1:4401/mcp`).
