# Docker-to-Host Router Ingress (`ROUTER_DOCKER_URL`)

The loopback Model Router (`127.0.0.1:4000`) and `home-inference-rig` (`127.0.0.1:8080`) never bind to `0.0.0.0`. Only the four router-using Docker app profiles (`open-webui`, `firecrawl`, `khoj`, `paperclip`) require `ROUTER_DOCKER_URL` in `.env` (`0600`) together with `ROUTER_API_KEY`.

Choose one supported ingress pattern:

## 1. Tailscale Serve HTTPS (Default)

Expose the loopback Model Router only to your private tailnet over HTTPS and point Docker containers at that hostname:

```bash
tailscale serve --bg --https=443 http://127.0.0.1:4000
tailscale serve status
```

Set in `.env` (`chmod 600 .env`):

```env
ROUTER_DOCKER_URL=https://<host>.<tailnet>.ts.net
```

See [`tailscale-serve.example`](tailscale-serve.example) for the complete command template.

## 2. Loopback-Scoped Caddy Bridge Proxy (Offline / LAN)

When Tailscale is unavailable, bind Caddy strictly to the Docker bridge gateway IP for the `hao-apps` network (never `0.0.0.0`). Compose creates `hao-apps` on first profile creation (`docker compose -f apps/docker-compose.yml --profile <app> create`), after which you can inspect its gateway IP:

```bash
docker network inspect hao-apps -f '{{(index .IPAM.Config 0).Gateway}}'
```

Verify `DOCKER_BRIDGE_IP` is non-empty and not `0.0.0.0` or `::` (for example `172.18.0.1`). [`Caddyfile.bridge.example`](Caddyfile.bridge.example) uses `bind {$DOCKER_BRIDGE_IP}` inside the site block so the socket stays strictly scoped to that interface and fails closed if unset. Run Caddy and set:

```env
ROUTER_DOCKER_URL=http://<DOCKER_BRIDGE_IP>:4000
```

Keep host firewall rules scoped so only traffic from the `hao-apps` bridge subnet can reach `<DOCKER_BRIDGE_IP>:4000`.

## 3. Linux `network_mode: host` (Escape Hatch)

Only for a single trusted container when neither pattern above fits, you may override that service in a local untracked `compose.override.yml` to use `network_mode: host` and `ROUTER_DOCKER_URL=http://127.0.0.1:4000`. Checked-in stacks under `apps/` never use `network_mode: host` and publish ports strictly on `127.0.0.1`.
