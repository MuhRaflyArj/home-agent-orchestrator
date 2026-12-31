import crypto from "node:crypto";
import fsSync from "node:fs";
import fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import Fastify, { type FastifyInstance, type FastifyReply, type FastifyRequest } from "fastify";

import { detectChromeExecutable } from "./chrome";
import { runPipeline, type PipelineOptions, type PipelineResult } from "./pipeline";
import { StoryboardSchema } from "./schema";

const JOB_ID_RE = /^[a-zA-Z0-9_-]{1,64}$/;
const MS_PER_DAY = 86_400_000;

export type RenderJobStatus = "queued" | "running" | "completed" | "failed";

export interface RenderJobRecord {
  job_id: string;
  status: RenderJobStatus;
  created_at: string;
  updated_at: string;
  output_path: string;
  duration_sec?: number;
  total_frames?: number;
  used_software_fallback?: boolean;
  error?: string;
}

export interface WorkerOptions {
  apiKey?: string;
  jobsDir?: string;
  routerUrl?: string;
  hwAccel?: boolean;
  retentionDays?: number;
  runPipelineFn?: (rawStoryboard: unknown, options: PipelineOptions) => Promise<PipelineResult>;
}

export function parseLoopbackListen(address: string): { host: string; port: number } {
  const trimmed = address.trim();
  const sep = trimmed.lastIndexOf(":");
  if (sep <= 0) {
    throw new Error(`Listen address must be strictly '127.0.0.1:<port>', got ${address}`);
  }
  const host = trimmed.slice(0, sep);
  const portStr = trimmed.slice(sep + 1);
  if (host !== "127.0.0.1" || !/^\d+$/.test(portStr)) {
    throw new Error(`Listen address must be strictly '127.0.0.1:<port>', got ${address}`);
  }
  const port = Number(portStr);
  if (port < 1 || port > 65535) {
    throw new Error(`Listen address port out of range: ${address}`);
  }
  return { host, port };
}

export async function pruneExpiredJobs(
  jobsDir: string,
  retentionDays: number,
  nowMs: number = Date.now(),
): Promise<string[]> {
  if (retentionDays <= 0) {
    return [];
  }
  let entries: fsSync.Dirent[];
  try {
    entries = await fs.readdir(jobsDir, { withFileTypes: true });
  } catch {
    return [];
  }
  const cutoffMs = nowMs - retentionDays * MS_PER_DAY;
  const removed: string[] = [];
  for (const entry of entries) {
    if (!entry.isDirectory() || !JOB_ID_RE.test(entry.name)) {
      continue;
    }
    const jobPath = path.join(jobsDir, entry.name);
    const statusPath = path.join(jobPath, "status.json");
    try {
      const record = JSON.parse(await fs.readFile(statusPath, "utf-8")) as RenderJobRecord;
      if (record.status !== "completed" && record.status !== "failed") {
        continue;
      }
      const updatedMs = Date.parse(record.updated_at);
      if (Number.isFinite(updatedMs) && updatedMs < cutoffMs) {
        await fs.rm(jobPath, { recursive: true, force: true });
        removed.push(entry.name);
      }
    } catch {
      continue;
    }
  }
  return removed;
}

function constantTimeTokenMatch(provided: string, expected: string): boolean {
  const a = Buffer.from(provided, "utf-8");
  const b = Buffer.from(expected, "utf-8");
  if (a.length !== b.length) {
    return false;
  }
  return crypto.timingSafeEqual(a, b);
}

async function readStatus(
  jobsDir: string,
  jobId: string,
): Promise<RenderJobRecord | null> {
  try {
    const record = JSON.parse(
      await fs.readFile(path.join(jobsDir, jobId, "status.json"), "utf-8"),
    ) as RenderJobRecord;
    if (
      !record ||
      typeof record !== "object" ||
      record.job_id !== jobId ||
      !["queued", "running", "completed", "failed"].includes(record.status) ||
      typeof record.created_at !== "string" ||
      typeof record.updated_at !== "string" ||
      typeof record.output_path !== "string"
    ) {
      return null;
    }
    return record;
  } catch {
    return null;
  }
}

async function listJobsFromDisk(jobsDir: string): Promise<RenderJobRecord[]> {
  let entries: fsSync.Dirent[];
  try {
    entries = await fs.readdir(jobsDir, { withFileTypes: true });
  } catch {
    return [];
  }
  const jobs: RenderJobRecord[] = [];
  for (const entry of entries) {
    if (!entry.isDirectory() || !JOB_ID_RE.test(entry.name)) {
      continue;
    }
    const record = await readStatus(jobsDir, entry.name);
    if (record) {
      jobs.push(record);
    }
  }
  jobs.sort((a, b) => a.created_at.localeCompare(b.created_at) || a.job_id.localeCompare(b.job_id));
  return jobs;
}

async function writeStatus(jobsDir: string, record: RenderJobRecord): Promise<void> {
  const jobDir = path.join(jobsDir, record.job_id);
  await fs.mkdir(jobDir, { recursive: true });
  await fs.writeFile(path.join(jobDir, "status.json"), JSON.stringify(record, null, 2) + "\n");
}

export function createWorkerApp(options: WorkerOptions = {}): FastifyInstance {
  const app = Fastify({ logger: false });
  const jobsDir = path.resolve(options.jobsDir ?? process.env.REMOTION_JOBS_DIR ?? "jobs/remotion");
  const routerUrl = options.routerUrl ?? process.env.ROUTER_URL ?? "http://127.0.0.1:4000";
  const defaultHwAccel = options.hwAccel ?? process.env.REMOTION_HW_ACCEL !== "false";
  const retentionDays =
    options.retentionDays ?? Number(process.env.REMOTION_JOB_RETENTION_DAYS ?? "7");
  const execPipeline = options.runPipelineFn ?? runPipeline;

  const jobs = new Map<string, RenderJobRecord>();
  const queue: Array<{ jobId: string; storyboard: unknown }> = [];
  let busy = false;

  function expectedApiKey(): string {
    return (options.apiKey ?? process.env.ROUTER_API_KEY ?? "").trim();
  }

  async function lookupJob(jobId: string): Promise<RenderJobRecord | null> {
    return jobs.get(jobId) ?? (await readStatus(jobsDir, jobId));
  }

  async function requireAuth(request: FastifyRequest, reply: FastifyReply): Promise<void> {
    const expected = expectedApiKey();
    if (!expected) {
      await reply.code(503).send({ detail: "ROUTER_API_KEY is not configured" });
      return;
    }
    const header = request.headers.authorization ?? "";
    const spaceIdx = header.indexOf(" ");
    const scheme = spaceIdx > 0 ? header.slice(0, spaceIdx) : "";
    const token = spaceIdx > 0 ? header.slice(spaceIdx + 1).trim() : "";
    if (scheme.toLowerCase() !== "bearer" || !token || !constantTimeTokenMatch(token, expected)) {
      await reply.code(401).send({ detail: "Missing or invalid Bearer token" });
    }
  }

  async function pumpQueue(): Promise<void> {
    if (busy) {
      return;
    }
    const next = queue.shift();
    if (!next) {
      return;
    }
    busy = true;
    const record = jobs.get(next.jobId);
    if (record) {
      const workDir = path.join(jobsDir, record.job_id);
      record.status = "running";
      record.updated_at = new Date().toISOString();
      await writeStatus(jobsDir, record);
      try {
        const result = await execPipeline(next.storyboard, {
          routerUrl,
          apiKey: expectedApiKey(),
          workDir,
          outputPath: record.output_path,
          hwAccel: defaultHwAccel,
        });
        record.status = "completed";
        record.duration_sec = result.durationSec;
        record.total_frames = result.totalFrames;
        record.used_software_fallback = result.usedSoftwareFallback;
      } catch (err) {
        record.status = "failed";
        record.error = err instanceof Error ? err.message : String(err);
      }
      record.updated_at = new Date().toISOString();
      await writeStatus(jobsDir, record);
      const removed = await pruneExpiredJobs(jobsDir, retentionDays);
      for (const id of removed) {
        jobs.delete(id);
      }
      // Terminal jobs live on disk; memory keeps only queued/running work.
      jobs.delete(next.jobId);
    }
    busy = false;
    if (queue.length > 0) {
      void pumpQueue();
    }
  }

  app.get("/healthz", async () => ({
    status: "ok",
    queue_depth: queue.length,
    busy,
    chrome: detectChromeExecutable() !== null,
  }));

  app.post("/renders", { preHandler: requireAuth }, async (request, reply) => {
    const parsed = StoryboardSchema.safeParse(request.body);
    if (!parsed.success) {
      return reply.code(400).send({
        detail: "Invalid storyboard payload",
        issues: parsed.error.issues,
      });
    }
    const now = new Date().toISOString();
    const jobId = `ren-${crypto.randomUUID().replace(/-/g, "").slice(0, 12)}`;
    const record: RenderJobRecord = {
      job_id: jobId,
      status: "queued",
      created_at: now,
      updated_at: now,
      output_path: path.join(jobsDir, jobId, "output.mp4"),
    };
    jobs.set(jobId, record);
    await writeStatus(jobsDir, record);
    queue.push({ jobId, storyboard: parsed.data });
    void pumpQueue();
    return reply.code(202).send({ job_id: jobId, status: record.status });
  });

  app.get("/renders", { preHandler: requireAuth }, async () => {
    const byId = new Map<string, RenderJobRecord>();
    for (const record of await listJobsFromDisk(jobsDir)) {
      byId.set(record.job_id, record);
    }
    for (const record of jobs.values()) {
      if (record.status === "queued" || record.status === "running") {
        byId.set(record.job_id, record);
      }
    }
    return { jobs: Array.from(byId.values()) };
  });

  app.get<{ Params: { jobId: string } }>(
    "/renders/:jobId",
    { preHandler: requireAuth },
    async (request, reply) => {
      const { jobId } = request.params;
      if (!JOB_ID_RE.test(jobId)) {
        return reply.code(400).send({ detail: "Invalid jobId" });
      }
      const record = await lookupJob(jobId);
      if (!record) {
        return reply.code(404).send({ detail: `Render job not found: ${jobId}` });
      }
      return record;
    },
  );

  app.get<{ Params: { jobId: string } }>(
    "/renders/:jobId/video",
    { preHandler: requireAuth },
    async (request, reply) => {
      const { jobId } = request.params;
      if (!JOB_ID_RE.test(jobId)) {
        return reply.code(400).send({ detail: "Invalid jobId" });
      }
      const record = await lookupJob(jobId);
      if (!record) {
        return reply.code(404).send({ detail: `Render job not found: ${jobId}` });
      }
      if (record.status !== "completed") {
        return reply.code(409).send({ detail: `Render job is ${record.status}, not completed` });
      }
      return reply.type("video/mp4").send(fsSync.createReadStream(record.output_path));
    },
  );

  return app;
}

async function startWorker(): Promise<void> {
  const apiKey = (process.env.ROUTER_API_KEY ?? "").trim();
  if (!apiKey) {
    throw new Error("Missing required environment variable: ROUTER_API_KEY");
  }
  const listen = process.env.REMOTION_LISTEN ?? "127.0.0.1:3001";
  const { host, port } = parseLoopbackListen(listen);
  const jobsDir = path.resolve(process.env.REMOTION_JOBS_DIR ?? "jobs/remotion");
  const retentionDays = Number(process.env.REMOTION_JOB_RETENTION_DAYS ?? "7");
  await fs.mkdir(jobsDir, { recursive: true });
  await pruneExpiredJobs(jobsDir, retentionDays);
  const app = createWorkerApp({ apiKey, jobsDir, retentionDays });
  await app.listen({ host, port });
  console.log(`[remotion-worker] listening on http://${host}:${port}`);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  startWorker().catch((err: unknown) => {
    console.error(`[remotion-worker] ERROR: ${err instanceof Error ? err.message : String(err)}`);
    process.exit(1);
  });
}
