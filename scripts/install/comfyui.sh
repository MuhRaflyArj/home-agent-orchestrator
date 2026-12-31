#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="$(cd "$INSTALL_DIR/.." && pwd)"
REPO_ROOT="$(cd "$SCRIPTS_DIR/.." && pwd)"
# shellcheck source=../lib/common.sh
source "$SCRIPTS_DIR/lib/common.sh"

DRY_RUN=0
TARGET_DIR="$HOME/src/ComfyUI"
MANIFEST="$REPO_ROOT/modules/comfyui/custom_nodes.yaml"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --dir)
      [[ $# -ge 2 ]] || die "--dir requires a value"
      TARGET_DIR="$2"
      shift 2
      ;;
    --manifest)
      [[ $# -ge 2 ]] || die "--manifest requires a value"
      MANIFEST="$2"
      shift 2
      ;;
    *)
      die "Usage: $0 [--dry-run] [--dir ~/src/ComfyUI] [--manifest path]"
      ;;
  esac
done

export PATH="$HOME/.local/bin:$PATH"
require_cmd uv
require_cmd git

cd "$REPO_ROOT"
MANIFEST_LINES="$(
  uv run --locked python - "$MANIFEST" <<'PY'
import sys
from pathlib import Path
from orchestrator.comfyui import load_custom_nodes_manifest

data = load_custom_nodes_manifest(Path(sys.argv[1]))
c = data["comfyui"]
print(f"COMFY\t{c['repo']}\t{c['ref']}")
for node in data["nodes"]:
    if node.get("enabled", True):
        req = "1" if node.get("requirements", False) else "0"
        print(f"NODE\t{node['name']}\t{node['repo']}\t{node['ref']}\t{req}")
PY
)"

if [[ "$DRY_RUN" -eq 1 ]]; then
  log "Dry run: target directory $TARGET_DIR"
  while IFS=$'\t' read -r kind a b c d; do
    if [[ "$kind" == "COMFY" ]]; then
      log "Would install ComfyUI from $a @ $b"
    elif [[ "$kind" == "NODE" ]]; then
      log "Would install node $a from $b @ $c (requirements=$d)"
    fi
  done <<< "$MANIFEST_LINES"
  exit 0
fi

while IFS=$'\t' read -r kind a b c d; do
  if [[ "$kind" == "COMFY" ]]; then
    if [[ ! -d "$TARGET_DIR/.git" ]]; then
      mkdir -p "$(dirname "$TARGET_DIR")"
      git clone "$a" "$TARGET_DIR"
    fi
    git -C "$TARGET_DIR" fetch --tags origin
    git -C "$TARGET_DIR" checkout --detach "$b"
    if [[ ! -x "$TARGET_DIR/.venv/bin/python" ]]; then
      uv venv "$TARGET_DIR/.venv"
    fi
    uv pip install --python "$TARGET_DIR/.venv/bin/python" -r "$TARGET_DIR/requirements.txt"
    mkdir -p "$TARGET_DIR/custom_nodes"
  elif [[ "$kind" == "NODE" ]]; then
    node_dir="$TARGET_DIR/custom_nodes/$a"
    if [[ ! -d "$node_dir/.git" ]]; then
      git clone "$b" "$node_dir"
    fi
    git -C "$node_dir" fetch origin "$c" || git -C "$node_dir" fetch origin
    git -C "$node_dir" checkout --detach "$c"
    if [[ "$d" == "1" && -f "$node_dir/requirements.txt" ]]; then
      uv pip install --python "$TARGET_DIR/.venv/bin/python" -r "$node_dir/requirements.txt"
    fi
  fi
done <<< "$MANIFEST_LINES"

log "ComfyUI installed at $TARGET_DIR (venv: $TARGET_DIR/.venv/bin/python)"
