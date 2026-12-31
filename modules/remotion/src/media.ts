import { execFile } from "node:child_process";
import fs from "node:fs/promises";
import path from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

export type FetchLike = typeof fetch;

export function assertLoopbackRouterUrl(rawUrl: string): string {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error(`Invalid router URL: ${rawUrl}`);
  }
  if (parsed.protocol !== "http:" || parsed.hostname !== "127.0.0.1" || !parsed.port) {
    throw new Error(`Router URL must be strictly http://127.0.0.1:<port>, got ${rawUrl}`);
  }
  const port = Number(parsed.port);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error(`Invalid router port in URL: ${rawUrl}`);
  }
  return parsed.origin;
}

function authHeaders(apiKey: string, extra?: Record<string, string>): Record<string, string> {
  return {
    Authorization: `Bearer ${apiKey}`,
    ...extra,
  };
}

export async function probeAudioDurationSec(
  filePath: string,
  ffprobeBin?: string,
): Promise<number> {
  const bin = ffprobeBin ?? process.env.FFPROBE_BIN ?? "ffprobe";
  const { stdout } = await execFileAsync(bin, [
    "-v",
    "error",
    "-show_entries",
    "format=duration",
    "-of",
    "default=noprint_wrappers=1:nokey=1",
    filePath,
  ]);
  const duration = Number.parseFloat(stdout.trim());
  if (!Number.isFinite(duration) || duration <= 0) {
    throw new Error(`ffprobe returned invalid duration for ${filePath}: ${stdout.trim()}`);
  }
  return duration;
}

export async function generateTtsAudio(opts: {
  routerUrl: string;
  apiKey: string;
  profile: string;
  voice: string;
  text: string;
  outputPath: string;
  fetchFn?: FetchLike;
}): Promise<void> {
  const baseUrl = assertLoopbackRouterUrl(opts.routerUrl);
  const doFetch = opts.fetchFn ?? fetch;
  const resp = await doFetch(`${baseUrl}/v1/audio/speech`, {
    method: "POST",
    headers: authHeaders(opts.apiKey, { "Content-Type": "application/json" }),
    body: JSON.stringify({
      model: opts.profile,
      voice: opts.voice,
      input: opts.text,
      response_format: "wav",
    }),
  });
  if (!resp.ok) {
    throw new Error(`TTS request failed with HTTP ${resp.status}`);
  }
  const bytes = Buffer.from(await resp.arrayBuffer());
  await fs.mkdir(path.dirname(opts.outputPath), { recursive: true });
  await fs.writeFile(opts.outputPath, bytes);
}

export async function generateImage(opts: {
  routerUrl: string;
  apiKey: string;
  profile: string;
  prompt: string;
  size: string;
  outputPath: string;
  fetchFn?: FetchLike;
}): Promise<void> {
  const baseUrl = assertLoopbackRouterUrl(opts.routerUrl);
  const doFetch = opts.fetchFn ?? fetch;
  const resp = await doFetch(`${baseUrl}/v1/images/generations`, {
    method: "POST",
    headers: authHeaders(opts.apiKey, { "Content-Type": "application/json" }),
    body: JSON.stringify({
      model: opts.profile,
      prompt: opts.prompt,
      size: opts.size,
      response_format: "b64_json",
    }),
  });
  if (!resp.ok) {
    throw new Error(`Image request failed with HTTP ${resp.status}`);
  }
  const payload = (await resp.json()) as {
    data?: Array<{ b64_json?: string; url?: string }>;
  };
  const first = payload.data?.[0];
  if (!first) {
    throw new Error("Image response did not include data[0]");
  }
  let bytes: Buffer;
  if (first.b64_json) {
    bytes = Buffer.from(first.b64_json, "base64");
  } else if (first.url) {
    // Only fetch loopback image URLs to avoid accidental off-host/cloud calls.
    assertLoopbackRouterUrl(first.url);
    const imgResp = await doFetch(first.url, { headers: authHeaders(opts.apiKey) });
    if (!imgResp.ok) {
      throw new Error(`Image download failed with HTTP ${imgResp.status}`);
    }
    bytes = Buffer.from(await imgResp.arrayBuffer());
  } else {
    throw new Error("Image response missing both b64_json and url");
  }
  await fs.mkdir(path.dirname(opts.outputPath), { recursive: true });
  await fs.writeFile(opts.outputPath, bytes);
}

interface ComfyHistoryEntry {
  outputs?: Record<
    string,
    {
      images?: Array<{ filename: string; subfolder?: string; type?: string }>;
    }
  >;
  status?: {
    status_str?: string;
    messages?: unknown[];
  };
}

function comfyExecutionFailure(
  entry: ComfyHistoryEntry | undefined,
  promptId: string,
): string | null {
  const status = entry?.status;
  if (!status || typeof status !== "object") {
    return null;
  }
  const messages = status.messages;
  if (Array.isArray(messages)) {
    for (const message of messages) {
      if (!Array.isArray(message) || message.length < 2) {
        continue;
      }
      const eventType: unknown = message[0];
      const rawData: unknown = message[1];
      if (eventType !== "execution_error" && eventType !== "execution_interrupted") {
        continue;
      }
      if (rawData && typeof rawData === "object" && !Array.isArray(rawData)) {
        const data = rawData as Record<string, unknown>;
        const detail = data.exception_message ?? data.message;
        if (typeof detail === "string" && detail) {
          return `ComfyUI execution failed for ${promptId}: ${detail}`;
        }
        const nodeParts: string[] = [];
        for (const key of ["node_id", "node_type"] as const) {
          const val = data[key];
          if ((typeof val === "string" || typeof val === "number") && String(val)) {
            nodeParts.push(`${key}=${String(val)}`);
          }
        }
        if (nodeParts.length > 0) {
          return `ComfyUI execution failed for ${promptId} (${eventType}: ${nodeParts.join(", ")})`;
        }
      }
      return `ComfyUI execution failed for ${promptId} (${eventType})`;
    }
  }
  const statusStr = status.status_str;
  if (
    typeof statusStr === "string" &&
    ["error", "failed", "cancelled", "canceled", "interrupted"].includes(statusStr.toLowerCase())
  ) {
    return `ComfyUI execution failed for ${promptId} with status ${statusStr}`;
  }
  return null;
}

function findComfyOutputImage(
  entry: ComfyHistoryEntry | undefined,
): { filename: string; subfolder: string; type: string } | null {
  if (!entry?.outputs) {
    return null;
  }
  for (const nodeOutput of Object.values(entry.outputs)) {
    const img = nodeOutput.images?.[0];
    if (img?.filename) {
      return {
        filename: img.filename,
        subfolder: img.subfolder ?? "",
        type: img.type ?? "output",
      };
    }
  }
  return null;
}

export async function generateComfyuiImage(opts: {
  routerUrl: string;
  apiKey: string;
  workflow: Record<string, unknown>;
  outputPath: string;
  fetchFn?: FetchLike;
  pollIntervalMs?: number;
  maxPolls?: number;
}): Promise<void> {
  const baseUrl = assertLoopbackRouterUrl(opts.routerUrl);
  const doFetch = opts.fetchFn ?? fetch;
  const pollIntervalMs = opts.pollIntervalMs ?? 500;
  const maxPolls = opts.maxPolls ?? 120;

  const submitResp = await doFetch(`${baseUrl}/upstream/comfyui/prompt`, {
    method: "POST",
    headers: authHeaders(opts.apiKey, { "Content-Type": "application/json" }),
    body: JSON.stringify({ prompt: opts.workflow }),
  });
  if (!submitResp.ok) {
    throw new Error(`ComfyUI prompt failed with HTTP ${submitResp.status}`);
  }
  const submitted = (await submitResp.json()) as { prompt_id?: string };
  if (!submitted.prompt_id) {
    throw new Error("ComfyUI response missing prompt_id");
  }

  let outputImage: { filename: string; subfolder: string; type: string } | null = null;
  for (let attempt = 0; attempt < maxPolls; attempt += 1) {
    const histResp = await doFetch(
      `${baseUrl}/upstream/comfyui/history/${encodeURIComponent(submitted.prompt_id)}`,
      { headers: authHeaders(opts.apiKey) },
    );
    if (!histResp.ok) {
      throw new Error(`ComfyUI history poll failed with HTTP ${histResp.status}`);
    }
    const history = (await histResp.json()) as Record<string, ComfyHistoryEntry>;
    const failure = comfyExecutionFailure(history[submitted.prompt_id], submitted.prompt_id);
    if (failure) {
      throw new Error(failure);
    }
    outputImage = findComfyOutputImage(history[submitted.prompt_id]);
    if (outputImage) {
      break;
    }
    if (pollIntervalMs > 0) {
      await new Promise((resolve) => setTimeout(resolve, pollIntervalMs));
    }
  }
  if (!outputImage) {
    throw new Error(`ComfyUI prompt ${submitted.prompt_id} timed out waiting for output image`);
  }

  const query = new URLSearchParams({
    filename: outputImage.filename,
    subfolder: outputImage.subfolder,
    type: outputImage.type,
  });
  const viewResp = await doFetch(`${baseUrl}/upstream/comfyui/view?${query.toString()}`, {
    headers: authHeaders(opts.apiKey),
  });
  if (!viewResp.ok) {
    throw new Error(`ComfyUI view fetch failed with HTTP ${viewResp.status}`);
  }
  const bytes = Buffer.from(await viewResp.arrayBuffer());
  await fs.mkdir(path.dirname(opts.outputPath), { recursive: true });
  await fs.writeFile(opts.outputPath, bytes);
}
