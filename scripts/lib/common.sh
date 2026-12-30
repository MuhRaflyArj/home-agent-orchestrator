#!/usr/bin/env bash
set -euo pipefail

log() { printf '[hao] %s\n' "$*"; }
warn() { printf '[hao] WARN: %s\n' "$*" >&2; }
die() { printf '[hao] ERROR: %s\n' "$*" >&2; exit 1; }

require_cmd() {
  local cmd="$1"
  command -v "$cmd" >/dev/null 2>&1 || die "Required command not found: $cmd"
}
