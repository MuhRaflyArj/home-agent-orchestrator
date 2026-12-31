# home-agent-orchestrator

Provider-agnostic agentic orchestration, self-hosted AI apps, and media pipelines — the companion repository to [`home-inference-rig`](https://github.com/MuhRaflyArj/home-inference-rig).

Talks to any OpenAI-compatible inference backend through a single unified `settings.yaml` and thin loopback Model Router (`127.0.0.1:4000`).

## Planned Stack

- **Core Orchestrator (Host Python / `uv`):** `hao` CLI, persistent SQLite WAL DAG queue (`tasks/*/task.yaml` + `queue.yaml`), checks (shell, Playwright, `ffprobe`), unified MCP server, and thin loopback Model Router (`127.0.0.1:4000`).
- **Host Agent CLIs & Knowledge:** **Hermes Agent**, **OpenCode**, and **Obsidian** (Copilot, Smart Connections, Local REST API / MCP, Firecrawl clipping).
- **Self-Hosted Docker Apps (`apps/`, profiled via `docker compose --profile <app>`):**
  - **Open WebUI** — primary web chat & multimodal interface
  - **SearXNG** — private, keyless web search (paired with Firecrawl)
  - **Dify** — visual LLM workflow & agent builder
  - **Khoj** — personal AI search & RAG
  - **Paperclip** — multi-agent organization & task orchestration UI
  - **Penpot** (+ Penpot MCP) — open-source Figma alternative
  - **Firecrawl** (+ Firecrawl MCP) — web crawling & clean Markdown extraction
  - **Qdrant** *(optional)* — shared vector database
  - **ntfy** *(optional)* — push notifications for jobs, renders, and alerts
- **Media Modules (`modules/`, opt-in):**
  - **Remotion** — Node 22 video rendering pipeline & concurrency-1 Fastify worker (`127.0.0.1:3001`)
  - **ComfyUI** — versioned audio/image/video workflow JSONs, custom-node manifest, and API client
- **2-Layer Monitoring & Usage Telemetry:**
  - **Layer 1 (`home-inference-rig`):** per-model/per-modality usage ledger (`usage.db`), Prometheus `/metrics`, GPU/RAM/`tmpfs`/swap health.
  - **Layer 2 (`home-agent-orchestrator`):** Langfuse tracing + Prometheus/Grafana/Alertmanager dashboards + optional `ntfy` alerts.

## Setup

1. Copy the secret-free templates and restrict permissions on `.env`:
   ```bash
   cp settings.example.yaml settings.yaml
   cp .env.example .env
   chmod 600 .env
   ```
2. Install Python dependencies (requires Python `>=3.11` and [`uv`](https://docs.astral.sh/uv/)):
   ```bash
   ./scripts/install/core.sh
   ```
   (Or run `uv sync --locked` directly.)
3. Validate configuration:
   ```bash
   uv run hao config check --settings settings.example.yaml --allow-missing-secrets
   uv run hao config check
   ```
4. Run the loopback Model Router (127.0.0.1:4000):
   ```bash
   uv run hao router --host 127.0.0.1 --port 4000
   ```
   Or install it as a user-level background service (systemd --user / launchd):
   ```bash
   ./scripts/install/services.sh --dry-run
   ./scripts/install/services.sh
   ```
5. Run the loopback smoke check (never calls paid cloud APIs):
   ```bash
   ./scripts/checks/providers.sh
   ```
6. First task (shipped in `tasks/demo/`: `task.yaml` + `prompt.md`). Run from the repository root with the router running (step 4) and `ROUTER_API_KEY` set in `.env`:
   ```bash
   uv run hao run tasks/demo/task.yaml --settings settings.example.yaml
   ```
   (Omit `--settings` to use the local `settings.yaml` copied in step 1.)
   `hao run` enqueues the task and prints `[hao] <job-id>: waiting_review` (an auto-generated ID like `demo-a1b2c3d4`). Inspect and approve it using that `<job-id>`:
   ```bash
   uv run hao status
   uv run hao report <job-id>
   uv run hao logs <job-id>
   uv run hao approve <job-id>
   uv run hao status <job-id>
   ```
   Expected result: the job is `waiting_review` with `- [PASS] prompt-present` and a one-line greeting in `jobs/<job-id>/report.md` (and the greeting in `jobs/<job-id>/logs/worker.log`); `hao approve <job-id>` marks it `completed`. The shell check (`test -f tasks/demo/prompt.md`) runs relative to the current working directory, so invoke `hao run` from the repository root; no files are modified.
   Other queue commands (enqueue-only; do not pre-enqueue before `hao run`, which always creates a new job on this branch):
   ```bash
   uv run hao enqueue tasks/demo/task.yaml --job-id demo
   ```
7. Run the unified MCP server (stdio or loopback HTTP on 127.0.0.1:4001):
   ```bash
   uv run hao mcp --transport stdio
   uv run hao mcp --transport http --host 127.0.0.1 --port 4001
   ```
8. Optional client sync — only for clients enabled in `settings.yaml` (`clients:`; all `false` by default, so basic setup needs no client configuration):
   ```bash
   ./scripts/install/clients.sh --settings settings.example.yaml --dry-run
   uv run hao sync-configs
   ```
9. Optional Docker apps — only for apps enabled in `settings.yaml` (`apps:`; all `false` by default, so basic setup needs no Docker). Configure Docker-to-host router ingress (`apps/ingress/README.md`) only for router-using apps (open-webui, firecrawl, khoj, paperclip), then check or start enabled Docker app profiles:
   ```bash
   ./scripts/checks/apps.sh --settings settings.example.yaml --all
   ./scripts/install/apps.sh --settings settings.example.yaml --dry-run
   ./scripts/install/apps.sh
   ```
   Loopback-only app ports: `open-webui` (`127.0.0.1:3000`), `searxng` (`127.0.0.1:8888`), `firecrawl` (`127.0.0.1:3002`), `dify` (`127.0.0.1:8081`), `khoj` (`127.0.0.1:42110`), `paperclip` (`127.0.0.1:3100`), `penpot` (`127.0.0.1:9001`, MCP `127.0.0.1:4401` / plugin `4400` / ws `4402`), `qdrant` (`127.0.0.1:6333`, gRPC `6334`), `ntfy` (`127.0.0.1:8090`), `observability` (`langfuse` `127.0.0.1:3010`, `prometheus` `127.0.0.1:9090`, `grafana` `127.0.0.1:3030`, `alertmanager` `127.0.0.1:9093`).
10. Built-in `sd-server` Image Studio UI (served by the loopback Model Router):
    - Open `http://127.0.0.1:4000/sd` (offline single-page UI, deferred LoRA selection).
    - JSON-only Bearer-authenticated endpoints (no URL query params): `POST /v1/images/models`, `POST /v1/images/loras`, `POST /v1/images/txt2img`, `POST /v1/images/img2img` (scoped strictly to `kind: "image"` profiles in `settings.yaml`).
11. Optional, opt-in (disabled by default in `settings.example.yaml`): Install, run, and verify the isolated Node 22 Remotion workspace & render worker (`127.0.0.1:3001`, see `modules/remotion/README.md`):
    ```bash
    ./scripts/install/remotion.sh
    npm --prefix modules/remotion run worker
    npm --prefix modules/remotion run server-render -- storyboard.json --out output.mp4
    uv run python -m orchestrator.services --service remotion --dry-run
    ./scripts/checks/remotion.sh --live --url http://127.0.0.1:3001
    ```
    MCP tools added on `hao mcp`: `render_video`, `get_render_status`.
12. Optional, opt-in (disabled by default in `settings.example.yaml`): Install and validate the ComfyUI workflow suite (see `modules/comfyui/README.md`):
    ```bash
    ./scripts/install/comfyui.sh --dry-run
    ./scripts/install/comfyui.sh
    ./scripts/checks/comfyui.sh
    ./scripts/checks/comfyui.sh --live --router-url http://127.0.0.1:4000
    ```
    MCP tools added on `hao mcp`: `list_comfyui_workflows`, `run_comfyui_workflow`.
13. Telemetry & Layer 1 contract (see `docs/telemetry-contract.md`):
    - Loopback Model Router exposes Bearer-authenticated `GET http://127.0.0.1:4000/metrics` (`text/plain; version=0.0.4`).
    - Set `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY`, and `LANGFUSE_SECRET_KEY` in `.env` to enable optional router tracing (`LANGFUSE_LOG_CONTENT=false` by default).

## Verification Gate

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
./scripts/checks/healthcheck.sh --settings settings.example.yaml
./scripts/checks/healthcheck.sh --live --json
```

## Security Baseline

- All local services bind strictly to `127.0.0.1`; remote and Docker-to-host access uses an explicit ingress layer (Tailscale Serve, loopback-scoped reverse proxy, or SSH tunnel).
- Non-secret config (`settings.yaml`) is separated from secrets (`.env`, `0600`, gitignored).

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
