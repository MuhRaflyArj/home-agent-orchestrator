#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="$(cd "$INSTALL_DIR/.." && pwd)"
REPO_ROOT="$(cd "$SCRIPTS_DIR/.." && pwd)"
# shellcheck source=../lib/common.sh
source "$SCRIPTS_DIR/lib/common.sh"

DRY_RUN=0
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
elif [[ $# -gt 0 ]]; then
  die "Usage: $0 [--dry-run]"
fi

if ! command -v node >/dev/null 2>&1; then
  die "Node 22 LTS is required for modules/remotion (install via fnm: fnm install 22 && fnm use 22)"
fi

NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]')"
if [[ "$NODE_MAJOR" -lt 22 ]]; then
  die "Node >= 22 is required (found $(node -v)); run: fnm install 22 && fnm use 22"
fi

require_cmd npm

if [[ "$DRY_RUN" -eq 1 ]]; then
  log "Dry run: would run 'npm ci' in $REPO_ROOT/modules/remotion (Node $(node -v))"
  exit 0
fi

log "Installing isolated Remotion dependencies (Node $(node -v))"
cd "$REPO_ROOT/modules/remotion"
npm ci
log "Done. Verify with: npm --prefix modules/remotion run typecheck && npm --prefix modules/remotion test"
