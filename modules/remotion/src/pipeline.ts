import fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { bundle } from "@remotion/bundler";
import { renderMedia, selectComposition } from "@remotion/renderer";

import { detectChromeExecutable, resolveHardwareAccel } from "./chrome";
import {
  assertLoopbackRouterUrl,
  generateComfyuiImage,
  generateImage,
  generateTtsAudio,
  probeAudioDurationSec,
  type FetchLike,
} from "./media";
import { computeTotalFrames, StoryboardSchema, type Scene, type Storyboard } from "./schema";

export interface RenderVideoOptions {
  storyboard: Storyboard;
  assetsDir: string;
  outputPath: string;
  hardwareAcceleration: "if-possible" | "disable";
  browserExecutable: string | null;
}

export interface PipelineOptions {
  routerUrl: string;
  apiKey: string;
  workDir: string;
  outputPath: string;
  hwAccel?: boolean;
}

export interface PipelineDeps {
  fetchFn: FetchLike;
  probeDuration: (filePath: string) => Promise<number>;
  renderVideo: (options: RenderVideoOptions) => Promise<void>;
}

export interface PipelineResult {
  outputPath: string;
  durationSec: number;
  totalFrames: number;
  usedSoftwareFallback: boolean;
  scenes: Scene[];
}

const ENTRY_POINT = fileURLToPath(new URL("./index.ts", import.meta.url));
const AUDIO_TAIL_PAD_SEC = 0.3;

async function defaultRenderVideo(options: RenderVideoOptions): Promise<void> {
  const serveUrl = await bundle({
    entryPoint: ENTRY_POINT,
    publicDir: options.assetsDir,
  });
  const inputProps = options.storyboard as unknown as Record<string, unknown>;
  const composition = await selectComposition({
    serveUrl,
    id: "StoryboardVideo",
    inputProps,
    browserExecutable: options.browserExecutable,
  });
  await renderMedia({
    composition,
    serveUrl,
    codec: "h264",
    outputLocation: options.outputPath,
    inputProps,
    browserExecutable: options.browserExecutable,
    hardwareAcceleration: options.hardwareAcceleration,
  });
}

export async function runPipeline(
  rawStoryboard: unknown,
  options: PipelineOptions,
  deps?: Partial<PipelineDeps>,
): Promise<PipelineResult> {
  const routerUrl = assertLoopbackRouterUrl(options.routerUrl);
  const parsed = StoryboardSchema.parse(rawStoryboard);
  const hwAccel = options.hwAccel ?? parsed.hwAccel;
  const storyboard: Storyboard = {
    ...parsed,
    hwAccel,
    scenes: parsed.scenes.map((scene) => ({ ...scene })),
  };

  const assetsDir = path.join(options.workDir, "assets");
  await fs.mkdir(assetsDir, { recursive: true });
  await fs.mkdir(path.dirname(options.outputPath), { recursive: true });

  const fetchFn = deps?.fetchFn ?? fetch;
  const probeDuration = deps?.probeDuration ?? probeAudioDurationSec;
  const renderVideo = deps?.renderVideo ?? defaultRenderVideo;

  // Phase 1: generate all TTS audio first to avoid GPU swap thrashing.
  for (let i = 0; i < storyboard.scenes.length; i += 1) {
    const scene = storyboard.scenes[i];
    if (!scene || scene.audioFile || !scene.narration) {
      continue;
    }
    const audioFile = `scene-${i}.wav`;
    await generateTtsAudio({
      routerUrl,
      apiKey: options.apiKey,
      profile: storyboard.ttsProfile,
      voice: storyboard.ttsVoice,
      text: scene.narration,
      outputPath: path.join(assetsDir, audioFile),
      fetchFn,
    });
    scene.audioFile = audioFile;
  }

  // Phase 2: sync scene durations via ffprobe before visual generation.
  for (const scene of storyboard.scenes) {
    if (!scene.audioFile) {
      continue;
    }
    const audioPath = path.join(assetsDir, scene.audioFile);
    const probed = await probeDuration(audioPath);
    scene.durationSec = Math.max(scene.durationSec, Number((probed + AUDIO_TAIL_PAD_SEC).toFixed(3)));
  }

  // Phase 3: generate all images / ComfyUI visuals only after TTS finishes.
  for (let i = 0; i < storyboard.scenes.length; i += 1) {
    const scene = storyboard.scenes[i];
    if (!scene || scene.imageFile) {
      continue;
    }
    const imageFile = `scene-${i}.png`;
    const imagePath = path.join(assetsDir, imageFile);
    if (scene.comfyuiWorkflow) {
      await generateComfyuiImage({
        routerUrl,
        apiKey: options.apiKey,
        workflow: scene.comfyuiWorkflow,
        outputPath: imagePath,
        fetchFn,
      });
      scene.imageFile = imageFile;
    } else if (scene.imagePrompt) {
      await generateImage({
        routerUrl,
        apiKey: options.apiKey,
        profile: storyboard.imageProfile,
        prompt: scene.imagePrompt,
        size: storyboard.imageSize,
        outputPath: imagePath,
        fetchFn,
      });
      scene.imageFile = imageFile;
    }
  }

  // Phase 4: render H.264 MP4 with automatic software fallback if hw accel fails.
  const browserExecutable = detectChromeExecutable();
  const requestedAccel = resolveHardwareAccel(hwAccel);
  let usedSoftwareFallback = false;
  try {
    await renderVideo({
      storyboard,
      assetsDir,
      outputPath: options.outputPath,
      hardwareAcceleration: requestedAccel,
      browserExecutable,
    });
  } catch (err) {
    if (!hwAccel) {
      throw err;
    }
    console.warn(`[remotion] hardware-accelerated render failed, retrying software: ${String(err)}`);
    usedSoftwareFallback = true;
    await renderVideo({
      storyboard: { ...storyboard, hwAccel: false },
      assetsDir,
      outputPath: options.outputPath,
      hardwareAcceleration: "disable",
      browserExecutable,
    });
  }

  const totalFrames = computeTotalFrames(storyboard.scenes, storyboard.fps);
  return {
    outputPath: options.outputPath,
    durationSec: Number((totalFrames / storyboard.fps).toFixed(3)),
    totalFrames,
    usedSoftwareFallback,
    scenes: storyboard.scenes,
  };
}

async function runCli(): Promise<void> {
  const [storyboardFile, outputFile] = process.argv.slice(2);
  if (!storyboardFile || !outputFile) {
    throw new Error("Usage: tsx src/pipeline.ts <storyboard.json> <output.mp4>");
  }
  const apiKey = (process.env.ROUTER_API_KEY ?? "").trim();
  if (!apiKey) {
    throw new Error("Missing required environment variable: ROUTER_API_KEY");
  }
  const routerUrl = process.env.ROUTER_URL ?? "http://127.0.0.1:4000";
  const raw = JSON.parse(await fs.readFile(storyboardFile, "utf-8")) as unknown;
  const workDir = path.join(path.dirname(path.resolve(outputFile)), ".remotion-work");
  const result = await runPipeline(raw, {
    routerUrl,
    apiKey,
    workDir,
    outputPath: path.resolve(outputFile),
  });
  console.log(JSON.stringify(result, null, 2));
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  runCli().catch((err: unknown) => {
    console.error(`[remotion] ERROR: ${err instanceof Error ? err.message : String(err)}`);
    process.exit(1);
  });
}
