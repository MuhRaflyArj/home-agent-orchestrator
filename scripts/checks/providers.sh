#!/usr/bin/env bash
set -euo pipefail

CHECKS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="$(cd "$CHECKS_DIR/.." && pwd)"
REPO_ROOT="$(cd "$SCRIPTS_DIR/.." && pwd)"
# shellcheck source=../lib/common.sh
source "$SCRIPTS_DIR/lib/common.sh"

export PATH="$HOME/.local/bin:$PATH"
require_cmd uv

cd "$REPO_ROOT"
if [[ $# -gt 0 ]]; then
  exec uv run --locked python -m orchestrator.checks_providers "$@"
else
  exec uv run --locked python -m orchestrator.checks_providers
fi
