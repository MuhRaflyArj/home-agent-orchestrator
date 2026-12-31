# ntfy (`--profile ntfy`, optional)

Self-hosted push notification server (disabled by default in `settings.example.yaml`) for `hao` review hooks, media renders, and alerting.

- **URL:** `http://127.0.0.1:8090` (loopback-only)
- **Health endpoint:** `http://127.0.0.1:8090/v1/health`

## Setup

1. Enable `apps.ntfy: true` in `settings.yaml` (or pass `--profile ntfy`):
   ```bash
   ./scripts/install/apps.sh --profile ntfy
   ```
2. Default access is `deny-all`. Create a user and bearer token inside the container (`docker exec -it <ntfy-container> ntfy user add --role=user hao` and `ntfy token add hao`), then store the token as `NTFY_TOKEN` in the root `.env` (`0600`).
