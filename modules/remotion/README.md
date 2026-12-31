# Remotion Video Pipeline (`modules/remotion/`)

Isolated Node 22 LTS / strict TypeScript workspace for generating narrated storyboard videos through the loopback Model Router (`http://127.0.0.1:4000`).

Python-only development and CI jobs do not require Node.

## Prerequisites

- **Node 22 LTS** (recommended via `fnm`: `fnm install 22 && fnm use 22`)
- **ffmpeg / ffprobe** on `PATH` (or `FFPROBE_BIN`)
- **Google Chrome / Chromium** (auto-detected on Linux/macOS, or set `REMOTION_CHROME_EXECUTABLE`; falls back to Remotion's managed browser)

## Install & Verify

```bash
./scripts/install/remotion.sh
npm --prefix modules/remotion run typecheck
npm --prefix modules/remotion test
```

## Batched Pipeline (`src/pipeline.ts`)

To avoid VRAM swap thrashing on single-GPU inference rigs, `runPipeline` runs strictly in four sequential phases:

1. **All TTS calls** (`POST /v1/audio/speech` -> `assets/scene-<i>.wav`)
2. **`ffprobe` timing sync** (updates each scene's `durationSec` to fit generated narration plus `0.3s` padding)
3. **All Image / ComfyUI calls** (`POST /v1/images/generations` or `/upstream/comfyui/*` -> `assets/scene-<i>.png`)
4. **H.264 `.mp4` render** (`@remotion/renderer` with `hwAccel` auto-fallback to software encoding if hardware acceleration fails)

Example storyboard JSON:

```json
{
  "title": "Rig Overview",
  "scenes": [
    {
      "title": "Welcome",
      "subtitle": "Local inference + orchestration",
      "narration": "Welcome to your home agent orchestrator.",
      "imagePrompt": "minimal dark studio desk, cinematic lighting"
    }
  ]
}
```

Render locally via the loopback router (`ROUTER_API_KEY` required):

```bash
ROUTER_URL=http://127.0.0.1:4000 npm --prefix modules/remotion run render -- storyboard.json output.mp4
```
