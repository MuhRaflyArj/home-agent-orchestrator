import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import { runPipeline } from "../src/pipeline";

const TINY_PNG_B64 = Buffer.from("png-bytes").toString("base64");

function makeMockFetch(log: string[]): typeof fetch {
  let ttsIdx = 0;
  let imgIdx = 0;
  return (async (input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    if (url.endsWith("/v1/audio/speech")) {
      log.push(`tts-${ttsIdx}`);
      ttsIdx += 1;
      return new Response(Buffer.from("wav-bytes"), { status: 200 });
    }
    if (url.endsWith("/v1/images/generations")) {
      log.push(`image-${imgIdx}`);
      imgIdx += 1;
      return Response.json({ data: [{ b64_json: TINY_PNG_B64 }] });
    }
    if (url.endsWith("/upstream/comfyui/prompt")) {
      log.push(`comfyui-${imgIdx}`);
      imgIdx += 1;
      return Response.json({ prompt_id: "p1" });
    }
    if (url.includes("/upstream/comfyui/history/p1")) {
      return Response.json({
        p1: { outputs: { "9": { images: [{ filename: "out.png", subfolder: "", type: "output" }] } } },
      });
    }
    if (url.includes("/upstream/comfyui/view")) {
      return new Response(Buffer.from("comfy-png"), { status: 200 });
    }
    throw new Error(`Unexpected fetch URL: ${url}`);
  }) as typeof fetch;
}

describe("runPipeline", () => {
  it("runs TTS, ffprobe, image/ComfyUI, and render in strict batched order", async () => {
    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "hao-remotion-"));
    try {
      const log: string[] = [];
      let probeIdx = 0;
      const result = await runPipeline(
        {
          title: "Batch Test",
          fps: 30,
          scenes: [
            { title: "One", narration: "First", imagePrompt: "studio desk", durationSec: 2 },
            {
              title: "Two",
              narration: "Second",
              comfyuiWorkflow: { "1": { class_type: "KSampler" } },
              durationSec: 2,
            },
          ],
        },
        {
          routerUrl: "http://127.0.0.1:4000",
          apiKey: "test-key",
          workDir: tmpDir,
          outputPath: path.join(tmpDir, "out.mp4"),
        },
        {
          fetchFn: makeMockFetch(log),
          probeDuration: async () => {
            log.push(`ffprobe-${probeIdx}`);
            const dur = probeIdx === 0 ? 4.2 : 3.0;
            probeIdx += 1;
            return dur;
          },
          renderVideo: async (opts) => {
            log.push("render");
            assert.equal(opts.hardwareAcceleration, "if-possible");
            assert.equal(opts.storyboard.scenes[0]?.durationSec, 4.5);
            assert.equal(opts.storyboard.scenes[1]?.durationSec, 3.3);
          },
        },
      );

      assert.deepEqual(log, [
        "tts-0",
        "tts-1",
        "ffprobe-0",
        "ffprobe-1",
        "image-0",
        "comfyui-1",
        "render",
      ]);
      assert.equal(result.usedSoftwareFallback, false);
      assert.equal(result.totalFrames, Math.round(4.5 * 30) + Math.round(3.3 * 30));
    } finally {
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  });

  it("falls back to software encoding when hardware-accelerated render fails", async () => {
    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "hao-remotion-"));
    try {
      const accelModes: string[] = [];
      const result = await runPipeline(
        {
          title: "Fallback Test",
          hwAccel: true,
          scenes: [{ title: "Only", durationSec: 2 }],
        },
        {
          routerUrl: "http://127.0.0.1:4000",
          apiKey: "test-key",
          workDir: tmpDir,
          outputPath: path.join(tmpDir, "out.mp4"),
        },
        {
          renderVideo: async (opts) => {
            accelModes.push(opts.hardwareAcceleration);
            if (accelModes.length === 1) {
              throw new Error("NVENC unavailable");
            }
          },
        },
      );

      assert.deepEqual(accelModes, ["if-possible", "disable"]);
      assert.equal(result.usedSoftwareFallback, true);
    } finally {
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  });

  it("rejects non-loopback router URLs before making any network call", async () => {
    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "hao-remotion-"));
    try {
      let called = false;
      await assert.rejects(
        () =>
          runPipeline(
            { title: "Cloud Reject", scenes: [{ title: "S1", narration: "hi" }] },
            {
              routerUrl: "https://api.openai.com",
              apiKey: "test-key",
              workDir: tmpDir,
              outputPath: path.join(tmpDir, "out.mp4"),
            },
            {
              fetchFn: (async () => {
                called = true;
                throw new Error("should not run");
              }) as typeof fetch,
            },
          ),
        /127\.0\.0\.1/,
      );
      assert.equal(called, false);
    } finally {
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  });
});
