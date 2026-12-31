# Layer 1 Telemetry Contract (`v1`)

Versioned contract between `home-inference-rig` (Repo 1, Layer 1) and `home-agent-orchestrator` (Repo 2, Layer 2).

> **Status: PROPOSED (Layer 1) / AVAILABLE (Layer 2).** The Layer 1
> `usage.db` ledger and `hir_*` `/metrics` surface below are a proposed
> contract only: no implementation of the named `hir_*` counters was
> found in the checked-out `home-inference-rig` repository. They must
> not be treated as available until a live target is verified (see
> [Enabling HIR alerts](#enabling-hir-alerts)). Layer 2 HAO router
> metrics are implemented independently and available without any
> HIR counters.

In the proposed design, Repo 1 stays lightweight and Docker-free by persisting cumulative counters in a local SQLite WAL ledger (`usage.db`) and exposing a Prometheus `/metrics` endpoint strictly on `127.0.0.1` (or tailnet-only ingress). Once implemented and enabled, Repo 2's optional `--profile observability` stack would scrape those metrics alongside Layer 2 router metrics.

## Contract Version & Security Rules

- **Version:** `v1` (expose `hir_telemetry_contract_info{version="1"} 1` as a gauge; PROPOSED, not yet emitted by Repo 1).
- **Binding:** Strictly `127.0.0.1` or tailnet-only Serve HTTPS; never bind `/metrics` to `0.0.0.0`.
- **No sensitive content:** Never record or export prompts, completions, audio bytes, images, API keys, or user identifiers in `usage.db` or `/metrics`.
- **Bounded labels:** Keep Prometheus label sets strictly bounded (`model`, `modality`, `endpoint`, `status_code`, `reason`). Never place request IDs, job IDs, or prompts in labels.

## Prometheus `/metrics` Surface (PROPOSED)

Endpoint: `GET /metrics` (`Content-Type: text/plain; version=0.0.4; charset=utf-8`). All `hir_*` metrics in this section are proposed names; none are required for HAO's own metrics.

### Per-Model / Per-Modality Usage Metrics

| Modality / Endpoint | Metric Name | Type | Labels |
| --- | --- | --- | --- |
| LLMs & Vision (`/v1/chat/completions`) | `hir_llm_tokens_total` | counter | `model`, `kind` (`prompt`, `cached`, `completion`, `reasoning`) |
| LLMs & Vision | `hir_llm_ttft_seconds` | histogram | `model` |
| LLMs & Vision | `hir_llm_prefill_tokens_per_second` | gauge | `model` |
| LLMs & Vision | `hir_llm_decode_tokens_per_second` | gauge | `model` |
| Image Gen (`/v1/images/generations`, ComfyUI) | `hir_image_generated_total` | counter | `model`, `engine` (`sd-server`, `comfyui`) |
| Image Gen | `hir_image_megapixels_total` | counter | `model`, `engine` |
| Image Gen | `hir_image_duration_seconds` | histogram | `model`, `engine` |
| Embeddings (`/v1/embeddings`) | `hir_embedding_tokens_total` | counter | `model` |
| Embeddings | `hir_embedding_items_total` | counter | `model` |
| Reranking (`/v1/rerank`) | `hir_rerank_queries_total` | counter | `model` |
| Reranking | `hir_rerank_documents_total` | counter | `model` |
| Decisions (`/v1/systemone`) | `hir_systemone_requests_total` | counter | `model`, `status_code` |
| Decisions | `hir_systemone_questions_total` | counter | `model`, `kind` (`noul`, `choice`, `score`) |
| Decisions | `hir_systemone_input_tokens_total` | counter | `model` |
| TTS (`/v1/audio/speech`) | `hir_tts_input_chars_total` | counter | `model` |
| TTS | `hir_tts_audio_seconds_total` | counter | `model` |
| TTS | `hir_tts_realtime_factor` | gauge | `model` |
| STT (`/v1/audio/transcriptions`) | `hir_stt_audio_seconds_total` | counter | `model` |
| STT | `hir_stt_output_chars_total` | counter | `model` |
| STT | `hir_stt_realtime_factor` | gauge | `model` |
| All modalities | `hir_request_duration_seconds` | histogram | `model`, `modality` |
| All modalities | `hir_requests_total` | counter | `model`, `modality`, `status_code` |

### Hardware, OS & Gateway Lifecycle Metrics

| Metric Name | Type | Labels | Description |
| --- | --- | --- | --- |
| `hir_gpu_utilization_ratio` | gauge | `gpu` | GPU compute utilization (`0.0` to `1.0`) |
| `hir_gpu_vram_used_bytes` | gauge | `gpu` | VRAM currently allocated |
| `hir_gpu_vram_total_bytes` | gauge | `gpu` | Total VRAM available |
| `hir_gpu_temperature_celsius` | gauge | `gpu` | GPU core temperature |
| `hir_gpu_power_watts` | gauge | `gpu` | Instantaneous GPU power draw |
| `hir_ramcache_used_bytes` | gauge | — | `/mnt/ramcache` tmpfs used bytes |
| `hir_ramcache_total_bytes` | gauge | — | `/mnt/ramcache` tmpfs total bytes |
| `hir_disk_free_bytes` | gauge | `mount` | Free NVMe space on model/cache mounts |
| `hir_gateway_loaded_models` | gauge | `model` | `1` when currently loaded in `/running`, else `0` |
| `hir_gateway_model_swaps_total` | counter | `model` | Heavy-group VRAM swaps performed |
| `hir_gateway_cold_start_seconds` | histogram | `model` | Cold-start load duration |
| `hir_gateway_idle_unloads_total` | counter | `model` | Idle TTL unloads triggered |
| `hir_gateway_http_errors_total` | counter | `status_code` | Auth (`401`), concurrency (`429`), and server/OOM (`500`, `502`, `503`) counts |
| `hir_service_up` | gauge | `service` | `1` when loopback healthcheck succeeds |

## SQLite Usage Ledger (`usage.db`) (PROPOSED)

Repo 1 is proposed to persist non-secret usage records in SQLite with `PRAGMA journal_mode=WAL` so cumulative totals survive restarts even while Layer 2 is offline. The schema below is proposed; no `usage.db` implementation was found in the checked-out HIR repository:

```sql
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    modality TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    model TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    duration_ms REAL NOT NULL,
    prompt_tokens INTEGER,
    cached_tokens INTEGER,
    completion_tokens INTEGER,
    reasoning_tokens INTEGER,
    items_count INTEGER,
    input_chars INTEGER,
    audio_seconds REAL,
    image_width INTEGER,
    image_height INTEGER,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events (ts);
CREATE INDEX IF NOT EXISTS idx_usage_events_model ON usage_events (model, modality);

CREATE TABLE IF NOT EXISTS model_totals (
    model TEXT NOT NULL,
    modality TEXT NOT NULL,
    requests_total INTEGER NOT NULL DEFAULT 0,
    errors_total INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    items_count INTEGER NOT NULL DEFAULT 0,
    input_chars INTEGER NOT NULL DEFAULT 0,
    audio_seconds REAL NOT NULL DEFAULT 0.0,
    images_count INTEGER NOT NULL DEFAULT 0,
    megapixels REAL NOT NULL DEFAULT 0.0,
    duration_ms_total REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (model, modality)
);
```

## Enabling HIR alerts

Keep the `home-inference-rig` scrape job in `apps/observability/prometheus.yml` commented out and the `hir-layer1-rig` group in `apps/observability/alerts.yml` commented out until a live target is verified:

1. Start `home-inference-rig` and fetch its `/metrics` directly with the expected auth, then confirm at least one named `hir_*` counter (and `hir_telemetry_contract_info{version="1"} 1`) is present.
2. Uncomment the `home-inference-rig` scrape job in `prometheus.yml` with the real ingress target, reload Prometheus, and confirm `up{job="home-inference-rig"} == 1` and the `hir_*` series appear.
3. Only then uncomment the `hir-layer1-rig` alert group in `alerts.yml` and reload. If step 1 or 2 fails, leave both commented: HAO Layer 2 metrics and the `hao-layer2-router` alerts keep working on their own.

## Layer 2 Router Metrics (`home-agent-orchestrator`) (AVAILABLE)

The loopback Model Router (`127.0.0.1:4000/metrics`, Bearer auth via `ROUTER_API_KEY`) exports these independently of any HIR counters — a fresh router already renders `hao_router_up 1` with no requests recorded, and no `hir_*` series is required:

- `hao_router_up` (gauge)
- `hao_router_requests_total{endpoint,profile,route,status_code}` (counter)
- `hao_router_request_duration_seconds_sum{endpoint,profile,route}` & `_count` (summary totals)
- `hao_router_upstream_errors_total{endpoint,profile,route}` (counter)
- `hao_router_tokens_total{endpoint,profile,kind}` (counter for `prompt`, `completion`, `cached`)
