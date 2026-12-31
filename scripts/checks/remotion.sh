#!/usr/bin/env bash
set -euo pipefail

CHECKS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="$(cd "$CHECKS_DIR/.." && pwd)"
REPO_ROOT="$(cd "$SCRIPTS_DIR/.." && pwd)"
# shellcheck source=../lib/common.sh
source "$SCRIPTS_DIR/lib/common.sh"

LIVE=0
WORKER_URL="http://127.0.0.1:3001"
ENV_FILE="$REPO_ROOT/.env"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --live)
      LIVE=1
      shift
      ;;
    --url)
      [[ $# -ge 2 ]] || die "--url requires a value"
      WORKER_URL="$2"
      shift 2
      ;;
    --env-file)
      [[ $# -ge 2 ]] || die "--env-file requires a value"
      ENV_FILE="$2"
      shift 2
      ;;
    *)
      die "Usage: $0 [--live] [--url http://127.0.0.1:3001] [--env-file .env]"
      ;;
  esac
done

require_cmd npm
log "Running Remotion typecheck and unit tests"
npm --prefix "$REPO_ROOT/modules/remotion" run typecheck
npm --prefix "$REPO_ROOT/modules/remotion" test

if [[ "$LIVE" -eq 0 ]]; then
  exit 0
fi

require_cmd curl
if [[ ! "$WORKER_URL" =~ ^http://127\.0\.0\.1:[0-9]+$ ]]; then
  die "Worker URL must be strictly http://127.0.0.1:<port>, got $WORKER_URL"
fi

if [[ -z "${ROUTER_API_KEY:-}" && -f "$ENV_FILE" ]]; then
  ROUTER_API_KEY="$(grep -E '^ROUTER_API_KEY=' "$ENV_FILE" | tail -n 1 | cut -d= -f2- | tr -d '\r' || true)"
fi
[[ -n "${ROUTER_API_KEY:-}" ]] || die "Missing ROUTER_API_KEY for live check"

hz_code="$(curl -sS -o /dev/null -w '%{http_code}' "$WORKER_URL/healthz")"
[[ "$hz_code" == "200" ]] || die "GET $WORKER_URL/healthz returned $hz_code (expected 200)"
log "PASS: GET $WORKER_URL/healthz -> 200"

unauth_code="$(curl -sS -o /dev/null -w '%{http_code}' "$WORKER_URL/renders")"
[[ "$unauth_code" == "401" ]] || die "Unauthenticated GET /renders returned $unauth_code (expected 401)"
log "PASS: GET $WORKER_URL/renders (no auth) -> 401"

auth_code="$(curl -sS -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $ROUTER_API_KEY" "$WORKER_URL/renders")"
[[ "$auth_code" == "200" ]] || die "Authenticated GET /renders returned $auth_code (expected 200)"
log "PASS: GET $WORKER_URL/renders (auth) -> 200"
