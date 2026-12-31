import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import { generateComfyuiImage } from "../src/media";

function makeFetch(history: Record<string, unknown>, log: string[]): typeof fetch {
  return (async (input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    if (url.endsWith("/upstream/comfyui/prompt")) {
      return Response.json({ prompt_id: "p1" });
    }
    if (url.includes("/upstream/comfyui/history/p1")) {
      log.push("history");
      return Response.json(history);
    }
    if (url.includes("/upstream/comfyui/view")) {
      log.push("view");
      return new Response(Buffer.from("png"), { status: 200 });
    }
    throw new Error(`Unexpected fetch URL: ${url}`);
  }) as typeof fetch;
}

async function run(history: Record<string, unknown>, log: string[]) {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "hao-media-"));
  try {
    await generateComfyuiImage({
      routerUrl: "http://127.0.0.1:4000",
      apiKey: "test-key",
      workflow: {},
      outputPath: path.join(tmpDir, "out.png"),
      fetchFn: makeFetch(history, log),
      pollIntervalMs: 0,
      maxPolls: 3,
    });
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
}

const failure = {
  status: {
    status_str: "error",
    messages: [
      { type: "execution_error", data: { exception_message: "node 9 exploded" } },
    ],
  },
};

describe("generateComfyuiImage", () => {
  it("reports execution failure promptly instead of accepting partial output", async () => {
    const log: string[] = [];
    await assert.rejects(
      () =>
        run(
          {
            p1: {
              outputs: { "9": { images: [{ filename: "partial.png", subfolder: "", type: "output" }] } },
              ...failure,
            },
          },
          log,
        ),
      /node 9 exploded/,
    );
    assert.deepEqual(log, ["history"]);
  });

  it("reports execution failure promptly instead of timing out on empty output", async () => {
    const log: string[] = [];
    await assert.rejects(
      () => run({ p1: { outputs: {}, ...failure } }, log),
      /node 9 exploded/,
    );
    assert.deepEqual(log, ["history"]);
  });
});
