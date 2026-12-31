#!/usr/bin/env tsx
import fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { assertLoopbackRouterUrl } from "./media";
import { runPipeline } from "./pipeline";
import type { RenderJobRecord } from "./worker";

interface CliArgs {
  storyboardFile: string;
  outFile: string;
  workerUrl: string;
  local: boolean;
  hwAccel: boolean;
}

function parseArgs(argv: string[]): CliArgs {
  let storyboardFile = "";
  let outFile = "output.mp4";
  let workerUrl = process.env.REMOTION_WORKER_URL ?? "http://127.0.0.1:3001";
  let local = false;
  let hwAccel = true;

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i] ?? "";
    if (arg === "--out" && argv[i + 1]) {
      outFile = argv[i + 1] ?? outFile;
      i += 1;
    } else if (arg === "--worker" && argv[i + 1]) {
      workerUrl = argv[i + 1] ?? workerUrl;
      i += 1;
    } else if (arg === "--local") {
      local = true;
    } else if (arg === "--no-hw-accel") {
      hwAccel = false;
    } else if (!arg.startsWith("-") && !storyboardFile) {
      storyboardFile = arg;
    } else {
      throw new Error(`Unknown or incomplete argument: ${arg}`);
    }
  }
  if (!storyboardFile) {
    throw new Error(
      "Usage: server-render <storyboard.json> [--out output.mp4] [--worker http://127.0.0.1:3001] [--local] [--no-hw-accel]",
    );
  }
  return { storyboardFile, outFile, workerUrl, local, hwAccel };
}

async function runCli(): Promise<void> {
  const args = parseArgs(process.argv.slice(2));
  const apiKey = (process.env.ROUTER_API_KEY ?? "").trim();
  if (!apiKey) {
    throw new Error("Missing required environment variable: ROUTER_API_KEY");
  }
  const storyboard = JSON.parse(await fs.readFile(args.storyboardFile, "utf-8")) as unknown;
  const outputPath = path.resolve(args.outFile);

  if (args.local) {
    const routerUrl = process.env.ROUTER_URL ?? "http://127.0.0.1:4000";
    const workDir = path.join(path.dirname(outputPath), ".remotion-work");
    const result = await runPipeline(storyboard, {
      routerUrl,
      apiKey,
      workDir,
      outputPath,
      hwAccel: args.hwAccel,
    });
    console.log(JSON.stringify(result, null, 2));
    return;
  }

  const baseUrl = assertLoopbackRouterUrl(args.workerUrl);
  const headers = { Authorization: `Bearer ${apiKey}` };
  const bodyObj =
    typeof storyboard === "object" && storyboard !== null && !Array.isArray(storyboard)
      ? { ...(storyboard as Record<string, unknown>), ...(args.hwAccel ? {} : { hwAccel: false }) }
      : storyboard;

  const submitResp = await fetch(`${baseUrl}/renders`, {
    method: "POST",
    headers: { ...headers, "Content-Type": "application/json" },
    body: JSON.stringify(bodyObj),
  });
  if (!submitResp.ok) {
    throw new Error(`Worker submit failed with HTTP ${submitResp.status}`);
  }
  const { job_id: jobId } = (await submitResp.json()) as { job_id: string };

  let status: RenderJobRecord;
  for (;;) {
    const pollResp = await fetch(`${baseUrl}/renders/${encodeURIComponent(jobId)}`, { headers });
    if (!pollResp.ok) {
      throw new Error(`Worker poll failed with HTTP ${pollResp.status}`);
    }
    status = (await pollResp.json()) as RenderJobRecord;
    if (status.status === "completed" || status.status === "failed") {
      break;
    }
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }

  console.log(JSON.stringify(status, null, 2));
  if (status.status === "failed") {
    throw new Error(status.error ?? `Render job ${jobId} failed`);
  }

  const videoResp = await fetch(`${baseUrl}/renders/${encodeURIComponent(jobId)}/video`, {
    headers,
  });
  if (!videoResp.ok) {
    throw new Error(`Video download failed with HTTP ${videoResp.status}`);
  }
  await fs.mkdir(path.dirname(outputPath), { recursive: true });
  await fs.writeFile(outputPath, Buffer.from(await videoResp.arrayBuffer()));
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  runCli().catch((err: unknown) => {
    console.error(`[server-render] ERROR: ${err instanceof Error ? err.message : String(err)}`);
    process.exit(1);
  });
}
