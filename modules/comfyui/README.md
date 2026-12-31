# ComfyUI Workflow Suite (`modules/comfyui/`)

Reproducible ComfyUI setup, pinned custom-node manifest, versioned API workflow templates, and Python client targeting `profiles.comfyui` (either `home-inference-rig`'s `llama-swap` `/upstream/comfyui` path or a dedicated remote ComfyUI host).

## Install

Install ComfyUI and pinned custom nodes into `~/src/ComfyUI` (matching `home-inference-rig`'s `configs/engines/comfyui.md`):

```bash
./scripts/install/comfyui.sh --dry-run
./scripts/install/comfyui.sh
```

Custom nodes and the ComfyUI release tag are pinned in [`custom_nodes.yaml`](custom_nodes.yaml).

## Versioned Workflows

- `workflows/image/txt2img_basic.json` — Checkpoint text-to-image workflow (`SaveImage`)
- `workflows/audio/stable_audio_basic.json` — Text-to-audio workflow (`SaveAudio`)
- `workflows/video/wan_t2v_basic.json` — Text-to-video workflow (`SaveWEBM`)

Replace `ckpt_name` values with weights installed in your ComfyUI `models/` directory before running on live hardware.

## Python Client & MCP Tools

- `orchestrator.comfyui.ComfyUIClient.from_settings(settings)` routes through the loopback Model Router (`http://127.0.0.1:4000/upstream/comfyui`) using `ROUTER_API_KEY`.
- Pass `direct=True` to call a remote/dedicated ComfyUI endpoint configured on `profiles.comfyui` directly.
- `hao mcp` exposes `list_comfyui_workflows` and `run_comfyui_workflow`.

## Verify

```bash
./scripts/checks/comfyui.sh
./scripts/checks/comfyui.sh --live --router-url http://127.0.0.1:4000
```
