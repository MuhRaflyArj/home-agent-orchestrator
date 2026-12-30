# home-agent-orchestrator

Provider-agnostic agentic orchestration, self-hosted AI apps, and media pipelines — the companion repository to [`home-inference-rig`](https://github.com/MuhRaflyArj/home-inference-rig).

Talks to any mix of local inference rigs, remote self-hosted hosts, and commercial APIs (OpenAI, Anthropic, Gemini, OpenRouter) through a single declarative `providers.yaml` registry and loopback Model Router (`127.0.0.1:4000`).

## Planned Stack

- **Core Orchestrator (Host Python / `uv`):** `hao` CLI, persistent SQLite WAL DAG queue (`tasks/*/task.yaml` + `queue.yaml`), isolated git worktrees, checks (shell, Playwright, `ffprobe`), unified MCP server, and thin loopback Model Router (`127.0.0.1:4000`).
- **Host Agent CLIs & Knowledge:** **Hermes Agent**, **OpenCode**, and **Obsidian** (Copilot, Smart Connections, Local REST API / MCP, Firecrawl clipping).
- **Self-Hosted Docker Apps (`apps/`, profiled via `docker compose --profile <app>`):**
  - **Open WebUI** — primary web chat & multimodal interface
  - **SearXNG** — private, keyless web search (paired with Firecrawl)
  - **Dify** — visual LLM workflow & agent builder
  - **Khoj** — personal AI search & RAG
  - **Paperclip** — multi-agent organization & task orchestration UI
  - **Penpot** (+ Penpot MCP) — open-source Figma alternative
  - **Firecrawl** (+ Firecrawl MCP) — web crawling & clean Markdown extraction
  - **ntfy** *(optional)* — push notifications for jobs, renders, and alerts
- **Media Modules (`modules/`, opt-in):**
  - **Remotion** — Node 22 video rendering pipeline & concurrency-1 Fastify worker (`127.0.0.1:3001`)
  - **ComfyUI** — versioned audio/image/video workflow JSONs, custom-node manifest, and API client
- **2-Layer Monitoring & Usage Telemetry:**
  - **Layer 1 (`home-inference-rig`):** per-model/per-modality usage ledger (`usage.db`), Prometheus `/metrics`, GPU/RAM/`tmpfs`/swap health.
  - **Layer 2 (`home-agent-orchestrator`):** Langfuse tracing & cloud spend + Prometheus/Grafana (or Uptime Kuma/Beszel) dashboards + optional `ntfy` alerts.

## Security Baseline

- All local services bind strictly to `127.0.0.1`; remote and Docker-to-host access uses an explicit ingress layer (Tailscale Serve, loopback-scoped reverse proxy, or SSH tunnel).
- Non-secret config (`providers.yaml`, `apps.yaml`) is separated from secrets (`.env`, `0600`, gitignored).

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
