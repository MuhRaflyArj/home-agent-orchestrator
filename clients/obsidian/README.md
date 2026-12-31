# Obsidian Vault RAG & MCP Setup

Connect Obsidian plugins to the loopback Model Router (`127.0.0.1:4000/v1`), wire Local REST API / MCP access, handle Electron/mobile CORS, and clip clean web pages with Firecrawl.

## 1. Generate Reference Config

```bash
./scripts/install/clients.sh --client obsidian
```

This writes a secret-free reference file to `~/.config/home-agent-orchestrator/obsidian.json` containing the router base URL, active profile names, Local REST API defaults, CORS origins, and Firecrawl scrape endpoint derived from `settings.yaml`.

| Setting | Default Value |
| --- | --- |
| Base URL | `http://127.0.0.1:4000/v1` |
| API Key | `ROUTER_API_KEY` from `.env` (never stored in `obsidian.json`) |
| Chat Profile | `chat-default` |
| Embeddings Profile | `embeddings` |
| Rerank Profile | `rerank` (`/v1/rerank`) |

## 2. Copilot for Obsidian

1. Open **Settings -> Community Plugins -> Copilot -> Model**.
2. Add a custom chat model:
   - **Provider:** `3rd party (openai-format)`
   - **Base URL:** `http://127.0.0.1:4000/v1`
   - **Model Name:** `chat-default`
   - **API Key:** `<your-ROUTER_API_KEY>`
   - **Enable CORS:** Turn **On** if streaming requests fail with a CORS error.
3. Add a custom embedding model:
   - **Provider:** `3rd party (openai-format)`
   - **Base URL:** `http://127.0.0.1:4000/v1`
   - **Model Name:** `embeddings`
   - **API Key:** `<your-ROUTER_API_KEY>`
4. Select both models as active and run a vault index.

## 3. Smart Connections

1. Open **Settings -> Community Plugins -> Smart Connections**.
2. Under **Embedding Model**:
   - **Model Platform:** `OpenAI` / `Custom (OpenAI-compatible)`
   - **Endpoint / Base URL:** `http://127.0.0.1:4000/v1` (do not append `/embeddings`)
   - **Model Key:** `embeddings`
   - **API Key:** `<your-ROUTER_API_KEY>`
3. Under **Smart Chat** (if enabled):
   - **Model Platform:** `Custom (OpenAI-compatible)`
   - **Endpoint / Base URL:** `http://127.0.0.1:4000/v1` (do not append `/chat/completions`)
   - **Model Key:** `chat-default`
   - **API Key:** `<your-ROUTER_API_KEY>`
4. If using a rerank-capable extension or custom script, target `http://127.0.0.1:4000/v1/rerank` with model `rerank`.

## 4. Local REST API & MCP

1. Install the **Local REST API** community plugin in Obsidian.
2. Keep it bound strictly to loopback:
   - HTTP (if enabled): `http://127.0.0.1:27123`
   - HTTPS: `https://127.0.0.1:27124`
3. Export its generated API key as `OBSIDIAN_API_KEY` in your shell or `~/.hermes/.env` (`0600`).

Example MCP snippet for **Hermes Agent** (`~/.hermes/config.yaml` under `mcp_servers`):

```yaml
mcp_servers:
  obsidian:
    command: "npx"
    args:
      - "-y"
      - "mcp-obsidian"
    env:
      OBSIDIAN_API_KEY: "${OBSIDIAN_API_KEY}"
      OBSIDIAN_HOST: "127.0.0.1"
      OBSIDIAN_PORT: "27123"
```

Example MCP snippet for **OpenCode** (`~/.config/opencode/opencode.json` under `mcp`):

```json
{
  "obsidian": {
    "type": "local",
    "command": ["npx", "-y", "mcp-obsidian"],
    "environment": {
      "OBSIDIAN_API_KEY": "{env:OBSIDIAN_API_KEY}",
      "OBSIDIAN_HOST": "127.0.0.1",
      "OBSIDIAN_PORT": "27123"
    }
  }
}
```

## 5. Electron & Mobile CORS Proxy

Browser `fetch()` calls from Obsidian send `Origin: app://obsidian.md` (desktop) or `Origin: capacitor://localhost` (mobile). If a plugin cannot use Obsidian's built-in `requestUrl` CORS toggle, place one of the loopback-scoped proxy templates in front of the Model Router:

- Caddy: [`cors-proxy.Caddyfile.example`](cors-proxy.Caddyfile.example)
- Nginx: [`cors-proxy.nginx.conf.example`](cors-proxy.nginx.conf.example)

Both bind strictly to `127.0.0.1:4040` and allow only `app://obsidian.md` and `capacitor://localhost`. Point Obsidian's Base URL at `http://127.0.0.1:4040/v1` (or terminate TLS in front of it on a Tailscale Serve hostname for mobile access).

## 6. Firecrawl Web-to-Markdown Clipping

When the self-hosted Firecrawl profile (`--profile firecrawl`) is running on `http://127.0.0.1:3002`, clip a page directly into your vault inbox as clean Markdown:

```bash
curl -fsS http://127.0.0.1:3002/v1/scrape \
  -H "Content-Type: application/json" \
  -d '{"url":"https://example.com/article","formats":["markdown"]}' \
  | jq -r '.data.markdown' > "/path/to/vault/Inbox/article.md"
```
