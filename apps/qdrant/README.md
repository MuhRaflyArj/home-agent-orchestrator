# Qdrant (`--profile qdrant`, optional)

Shared vector database (disabled by default in `settings.example.yaml`) for `qwen3-vl-embedding-2b` vectors across Dify, Khoj, custom RAG scripts, and Obsidian pipelines.

- **HTTP URL:** `http://127.0.0.1:6333` (internal: `http://qdrant:6333`)
- **gRPC port:** `127.0.0.1:6334`
- **Health endpoint:** `http://127.0.0.1:6333/healthz`

## Setup

1. Set `QDRANT_API_KEY` in the root `.env` (`0600`). See [`.env.example`](.env.example).
2. Enable `apps.qdrant: true` in `settings.yaml` (or pass `--profile qdrant`):
   ```bash
   ./scripts/install/apps.sh --profile qdrant
   ```

> Warning: `./scripts/install/apps.sh` rejects an empty or placeholder `QDRANT_API_KEY`. Running `docker compose up` directly without `QDRANT_API_KEY` leaves Qdrant unauthenticated.
