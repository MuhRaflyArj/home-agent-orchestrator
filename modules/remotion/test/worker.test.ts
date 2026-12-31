import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import { createWorkerApp, parseLoopbackListen, pruneExpiredJobs } from "../src/worker";

describe("parseLoopbackListen", () => {
  it("accepts 127.0.0.1:<port> and rejects non-loopback hosts", () => {
    assert.deepEqual(parseLoopbackListen("127.0.0.1:3001"), { host: "127.0.0.1", port: 3001 });
    assert.throws(() => parseLoopbackListen("0.0.0.0:3001"));
    assert.throws(() => parseLoopbackListen("localhost:3001"));
    assert.throws(() => parseLoopbackListen("127.0.0.1:0"));
    assert.throws(() => parseLoopbackListen("127.0.0.1:70000"));
  });
});

describe("createWorkerApp", () => {
  it("enforces Bearer auth, validates payloads, and serializes renders at concurrency 1", async () => {
    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "hao-worker-"));
    let active = 0;
    let maxInFlight = 0;

    const app = createWorkerApp({
      apiKey: "worker-secret",
      jobsDir: tmpDir,
      retentionDays: 7,
      runPipelineFn: async (_raw, opts) => {
        active += 1;
        maxInFlight = Math.max(maxInFlight, active);
        await new Promise((resolve) => setTimeout(resolve, 40));
        await fs.mkdir(path.dirname(opts.outputPath), { recursive: true });
        await fs.writeFile(opts.outputPath, Buffer.from("fake-mp4"));
        active -= 1;
        return {
          outputPath: opts.outputPath,
          durationSec: 4,
          totalFrames: 120,
          usedSoftwareFallback: false,
          scenes: [],
        };
      },
    });

    try {
      const hz = await app.inject({ method: "GET", url: "/healthz" });
      assert.equal(hz.statusCode, 200);
      assert.equal(hz.json().status, "ok");

      assert.equal((await app.inject({ method: "GET", url: "/renders" })).statusCode, 401);
      assert.equal(
        (await app.inject({ method: "POST", url: "/renders", payload: {} })).statusCode,
        401,
      );

      const headers = { authorization: "Bearer worker-secret" };
      assert.equal(
        (await app.inject({ method: "POST", url: "/renders", headers, payload: {} })).statusCode,
        400,
      );
      assert.equal(
        (await app.inject({ method: "GET", url: "/renders/bad$id", headers })).statusCode,
        400,
      );

      const payload = { title: "Demo", scenes: [{ title: "S1" }] };
      const [r1, r2] = await Promise.all([
        app.inject({ method: "POST", url: "/renders", headers, payload }),
        app.inject({ method: "POST", url: "/renders", headers, payload }),
      ]);
      assert.equal(r1.statusCode, 202);
      assert.equal(r2.statusCode, 202);
      const id1 = r1.json().job_id as string;
      const id2 = r2.json().job_id as string;

      let done = false;
      for (let i = 0; i < 50; i += 1) {
        const list = (await app.inject({ method: "GET", url: "/renders", headers })).json() as {
          jobs: Array<{ job_id: string; status: string }>;
        };
        if (list.jobs.every((j) => j.status === "completed")) {
          done = true;
          break;
        }
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
      assert.equal(done, true);
      assert.equal(maxInFlight, 1);

      const s1 = await app.inject({ method: "GET", url: `/renders/${id1}`, headers });
      assert.equal(s1.statusCode, 200);
      assert.equal(s1.json().status, "completed");

      const vid = await app.inject({ method: "GET", url: `/renders/${id2}/video`, headers });
      assert.equal(vid.statusCode, 200);
      assert.equal(vid.headers["content-type"], "video/mp4");
      assert.equal(vid.body, "fake-mp4");
    } finally {
      await app.close();
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  });
});

describe("createWorkerApp restart persistence", () => {
  it("serves completed jobs from disk after restart and prunes expired listings", async () => {
    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "hao-worker-restart-"));
    const headers = { authorization: "Bearer worker-secret" };
    const pipeline = async (_raw: unknown, opts: { outputPath: string }) => {
      await fs.mkdir(path.dirname(opts.outputPath), { recursive: true });
      await fs.writeFile(opts.outputPath, Buffer.from("fake-mp4"));
      return {
        outputPath: opts.outputPath,
        durationSec: 4,
        totalFrames: 120,
        usedSoftwareFallback: false,
        scenes: [],
      };
    };
    const makeApp = () =>
      createWorkerApp({
        apiKey: "worker-secret",
        jobsDir: tmpDir,
        retentionDays: 7,
        runPipelineFn: pipeline,
      });
    const waitCompleted = async (
      app: ReturnType<typeof makeApp>,
      id: string,
    ): Promise<void> => {
      for (let i = 0; i < 50; i += 1) {
        const resp = await app.inject({ method: "GET", url: `/renders/${id}`, headers });
        if (resp.statusCode === 200 && resp.json().status === "completed") {
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
      throw new Error(`job ${id} did not complete`);
    };
    try {
      const first = makeApp();
      const created = await first.inject({
        method: "POST",
        url: "/renders",
        headers,
        payload: { title: "Demo", scenes: [{ title: "S1" }] },
      });
      assert.equal(created.statusCode, 202);
      const id = created.json().job_id as string;
      await waitCompleted(first, id);
      await first.close();

      // Expired completed job written directly to disk; should be pruned on next render.
      const expiredDir = path.join(tmpDir, "old-done");
      await fs.mkdir(expiredDir, { recursive: true });
      await fs.writeFile(
        path.join(expiredDir, "status.json"),
        JSON.stringify({
          job_id: "old-done",
          status: "completed",
          created_at: "2020-01-01T00:00:00Z",
          updated_at: "2020-01-01T00:00:00Z",
          output_path: path.join(expiredDir, "output.mp4"),
        }),
      );

      const second = makeApp();
      try {
        const list = await second.inject({ method: "GET", url: "/renders", headers });
        assert.equal(list.statusCode, 200);
        const listed = list.json().jobs as Array<{ job_id: string; status: string }>;
        assert.ok(listed.some((j) => j.job_id === id && j.status === "completed"));

        const single = await second.inject({ method: "GET", url: `/renders/${id}`, headers });
        assert.equal(single.statusCode, 200);
        assert.equal(single.json().status, "completed");
        const video = await second.inject({ method: "GET", url: `/renders/${id}/video`, headers });
        assert.equal(video.statusCode, 200);
        assert.equal(video.body, "fake-mp4");

        const secondCreated = await second.inject({
          method: "POST",
          url: "/renders",
          headers,
          payload: { title: "Demo", scenes: [{ title: "S1" }] },
        });
        await waitCompleted(second, secondCreated.json().job_id as string);
        const after = await second.inject({ method: "GET", url: "/renders", headers });
        const afterIds = (after.json().jobs as Array<{ job_id: string }>).map((j) => j.job_id);
        assert.ok(!afterIds.includes("old-done"));
        assert.ok(afterIds.includes(id));
      } finally {
        await second.close();
      }
    } finally {
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  });

  it("skips malformed status.json missing created_at when listing renders", async () => {
    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "hao-worker-malformed-"));
    const headers = { authorization: "Bearer worker-secret" };
    const app = createWorkerApp({
      apiKey: "worker-secret",
      jobsDir: tmpDir,
      retentionDays: 7,
    });
    try {
      const badDir = path.join(tmpDir, "bad-missing-created");
      await fs.mkdir(badDir, { recursive: true });
      await fs.writeFile(
        path.join(badDir, "status.json"),
        JSON.stringify({
          job_id: "bad-missing-created",
          status: "completed",
          updated_at: "2026-12-31T00:00:00Z",
          output_path: path.join(badDir, "output.mp4"),
        }),
      );

      const badUpdatedDir = path.join(tmpDir, "bad-updated-type");
      await fs.mkdir(badUpdatedDir, { recursive: true });
      await fs.writeFile(
        path.join(badUpdatedDir, "status.json"),
        JSON.stringify({
          job_id: "bad-updated-type",
          status: "completed",
          created_at: "2026-12-31T00:00:00Z",
          updated_at: 12345,
          output_path: path.join(badUpdatedDir, "output.mp4"),
        }),
      );

      const goodDir = path.join(tmpDir, "good-job");
      await fs.mkdir(goodDir, { recursive: true });
      await fs.writeFile(
        path.join(goodDir, "status.json"),
        JSON.stringify({
          job_id: "good-job",
          status: "completed",
          created_at: "2026-12-31T00:00:00Z",
          updated_at: "2026-12-31T00:00:00Z",
          output_path: path.join(goodDir, "output.mp4"),
        }),
      );

      const list = await app.inject({ method: "GET", url: "/renders", headers });
      assert.equal(list.statusCode, 200);
      const jobs = list.json().jobs as Array<{ job_id: string }>;
      assert.deepEqual(
        jobs.map((j) => j.job_id),
        ["good-job"],
      );
    } finally {
      await app.close();
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  });

  it("persists failed jobs across restart for list and detail endpoints", async () => {
    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "hao-worker-failed-"));
    const headers = { authorization: "Bearer worker-secret" };
    const makeApp = () =>
      createWorkerApp({
        apiKey: "worker-secret",
        jobsDir: tmpDir,
        retentionDays: 7,
        runPipelineFn: async () => {
          throw new Error("render boom");
        },
      });
    try {
      const first = makeApp();
      const created = await first.inject({
        method: "POST",
        url: "/renders",
        headers,
        payload: { title: "Demo", scenes: [{ title: "S1" }] },
      });
      assert.equal(created.statusCode, 202);
      const id = created.json().job_id as string;

      let failed = false;
      for (let i = 0; i < 50; i += 1) {
        const resp = await first.inject({ method: "GET", url: `/renders/${id}`, headers });
        if (resp.statusCode === 200 && resp.json().status === "failed") {
          failed = true;
          break;
        }
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
      assert.equal(failed, true);
      await first.close();

      const second = makeApp();
      try {
        const list = await second.inject({ method: "GET", url: "/renders", headers });
        assert.equal(list.statusCode, 200);
        const listed = list.json().jobs as Array<{
          job_id: string;
          status: string;
          error?: string;
        }>;
        const entry = listed.find((j) => j.job_id === id);
        assert.ok(entry);
        assert.equal(entry.status, "failed");
        assert.equal(entry.error, "render boom");

        const single = await second.inject({ method: "GET", url: `/renders/${id}`, headers });
        assert.equal(single.statusCode, 200);
        assert.equal(single.json().job_id, id);
        assert.equal(single.json().status, "failed");
        assert.equal(single.json().error, "render boom");
      } finally {
        await second.close();
      }
    } finally {
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  });
});

describe("pruneExpiredJobs", () => {
  it("deletes expired completed/failed jobs while keeping recent and active ones", async () => {
    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), "hao-prune-"));
    try {
      const now = Date.parse("2026-12-31T00:00:00Z");
      const oldIso = "2026-12-01T00:00:00Z";
      const freshIso = "2026-12-30T00:00:00Z";

      for (const [id, status, updatedAt] of [
        ["old-done", "completed", oldIso],
        ["old-running", "running", oldIso],
        ["fresh-done", "completed", freshIso],
      ]) {
        const dir = path.join(tmpDir, id);
        await fs.mkdir(dir, { recursive: true });
        await fs.writeFile(
          path.join(dir, "status.json"),
          JSON.stringify({ job_id: id, status, updated_at: updatedAt }),
        );
      }

      const removed = await pruneExpiredJobs(tmpDir, 7, now);
      assert.deepEqual(removed, ["old-done"]);
      const remaining = (await fs.readdir(tmpDir)).sort();
      assert.deepEqual(remaining, ["fresh-done", "old-running"]);
    } finally {
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  });
});
