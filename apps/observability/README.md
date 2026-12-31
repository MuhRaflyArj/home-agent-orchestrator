# Observability (`--profile observability`, optional)

Layer 2 observability stack combining **Langfuse** (v2, lightweight Postgres-backed), **Prometheus**, **Alertmanager** (routed to optional `ntfy`), and **Grafana** with a provisioned starter dashboard.

Disabled by default in `settings.example.yaml`.

- **Langfuse UI:** `http://127.0.0.1:3010`
- **Prometheus:** `http://127.0.0.1:9090` (health: `/-/healthy`)
- **Grafana:** `http://127.0.0.1:3030` (health: `/api/health`)
- **Alertmanager:** `http://127.0.0.1:9093`

## Setup

1. Set `LANGFUSE_DB_PASSWORD`, `LANGFUSE_NEXTAUTH_SECRET`, `LANGFUSE_SALT`, and `GRAFANA_ADMIN_PASSWORD` in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. Enable `apps.observability: true` in `settings.yaml` (or pass `--profile observability`):
   ```bash
   ./scripts/install/apps.sh --profile observability
   ```
3. To create the first Langfuse account, temporarily set `LANGFUSE_DISABLE_SIGNUP=false`, start the stack, sign up, create a project API key, restore `LANGFUSE_DISABLE_SIGNUP=true`, and set `LANGFUSE_BASE_URL=http://127.0.0.1:3010`, `LANGFUSE_PUBLIC_KEY`, and `LANGFUSE_SECRET_KEY` in `.env` for the Model Router.
4. By default Prometheus scrapes only itself and Alertmanager. HAO's own metrics are available independently at the loopback router (`http://127.0.0.1:4000/metrics`, Bearer `ROUTER_API_KEY`) with no HIR counters. To scrape them, uncomment the `hao-router` job in [`prometheus.yml`](prometheus.yml) with your ingress target.
5. The HIR Layer 1 contract is PROPOSED (no `hir_*` implementation found yet). Verify a live target first — fetch its `/metrics` and confirm a named `hir_*` counter — then uncomment the `home-inference-rig` scrape job in [`prometheus.yml`](prometheus.yml), reload, confirm `up{job="home-inference-rig"} == 1`, and only then uncomment the `hir-layer1-rig` group in [`alerts.yml`](alerts.yml) (see [`../../docs/telemetry-contract.md`](../../docs/telemetry-contract.md)).
6. Pair with `--profile ntfy` so [`alertmanager.yml`](alertmanager.yml) delivers alerts to `http://ntfy:80/hao-alerts` (configure authentication headers or a reverse proxy when `ntfy` uses `deny-all`).
