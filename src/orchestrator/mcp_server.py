"""Minimal JSON-RPC 2.0 MCP server exposing Milestone 2 orchestration tools."""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, TextIO, cast, get_args
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request

from orchestrator.comfyui import (
    ComfyUIClient,
    apply_workflow_overrides,
    list_workflows,
    load_workflow,
)
from orchestrator.config import is_placeholder_secret, parse_loopback_listen
from orchestrator.queue import JobStatus, JobStore, load_task_spec

_MCP_PROTOCOL_VERSION = "2024-11-05"
_JOB_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "enqueue_task",
        "description": "Enqueue a task.yaml file into the SQLite WAL job queue.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_file": {"type": "string"},
                "job_id": {"type": "string"},
            },
            "required": ["task_file"],
        },
    },
    {
        "name": "get_job_status",
        "description": "Return persisted status metadata for a single job.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "get_job_report",
        "description": "Return the Markdown report for a job.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "list_jobs",
        "description": "List queued and executed jobs, optionally filtered by status.",
        "inputSchema": {
            "type": "object",
            "properties": {"status": {"type": "string"}},
        },
    },
    {
        "name": "approve_job",
        "description": "Approve or reject a job waiting in waiting_review.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "reject": {"type": "boolean"},
                "reason": {"type": "string"},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "render_video",
        "description": "Submit a storyboard JSON object or file to the loopback Remotion worker.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "storyboard": {"type": "object"},
                "storyboard_file": {"type": "string"},
            },
        },
    },
    {
        "name": "get_render_status",
        "description": "Return status metadata for a Remotion render job.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "list_comfyui_workflows",
        "description": "List bundled versioned ComfyUI workflow JSON templates.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "run_comfyui_workflow",
        "description": "Submit a bundled or inline ComfyUI workflow through the loopback router.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow_name": {"type": "string"},
                "workflow": {"type": "object"},
                "prompt": {"type": "string"},
                "negative_prompt": {"type": "string"},
                "seed": {"type": "integer"},
                "steps": {"type": "integer"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "wait": {"type": "boolean"},
            },
        },
    },
]

_VALID_STATUSES = frozenset(get_args(JobStatus))


def _validate_loopback_http_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None:
        raise ValueError(f"Service URL must be strictly http://127.0.0.1:<port>, got {url!r}")
    parse_loopback_listen(f"{parsed.hostname}:{parsed.port}")
    return f"http://{parsed.hostname}:{parsed.port}"


def _text_result(data: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = data if isinstance(data, str) else json.dumps(data)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _rpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


class McpServer:
    """Minimal MCP server backed by JobStore, loopback Remotion worker, and ComfyUI."""

    def __init__(
        self,
        store: JobStore,
        *,
        remotion_url: str = "http://127.0.0.1:3001",
        router_url: str = "http://127.0.0.1:4000",
        http_client: httpx.Client | None = None,
    ) -> None:
        self.store = store
        self.remotion_url = remotion_url
        self.router_url = router_url
        self.http_client = http_client

    def _remotion_request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        base_url = _validate_loopback_http_url(self.remotion_url)
        token = os.environ.get("ROUTER_API_KEY", "").strip()
        if is_placeholder_secret(token):
            raise ValueError(
                "Missing or placeholder required secret environment variable: ROUTER_API_KEY"
            )
        headers = {"Authorization": f"Bearer {token}"}
        owns_client = self.http_client is None
        client = self.http_client if self.http_client is not None else httpx.Client(timeout=30.0)
        try:
            resp = client.request(method, f"{base_url}{path}", headers=headers, json=payload)
        finally:
            if owns_client:
                client.close()
        if not 200 <= resp.status_code < 300:
            raise ValueError(f"Remotion worker {method} {path} returned HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Remotion worker returned non-object JSON response")
        return data

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Execute a single registered MCP tool and return an MCP tool result."""
        try:
            if name == "enqueue_task":
                task_file = Path(str(arguments["task_file"]))
                job_id_raw = arguments.get("job_id")
                job = self.store.enqueue(
                    load_task_spec(task_file),
                    job_id=str(job_id_raw) if job_id_raw is not None else None,
                )
                return _text_result({"job_id": job.job_id, "status": job.status})

            if name == "get_job_status":
                job = self.store.get(str(arguments["job_id"]))
                return _text_result(
                    {
                        "job_id": job.job_id,
                        "task_id": job.task_id,
                        "title": job.title,
                        "status": job.status,
                        "worker": job.worker,
                        "profile": job.profile,
                        "attempts": job.attempts,
                        "review_rounds": job.review_rounds,
                        "error": job.error,
                    }
                )

            if name == "get_job_report":
                job_id = str(arguments["job_id"])
                report_path = self.store.job_dir(job_id) / "report.md"
                if not report_path.is_file():
                    return _text_result(f"Report not found for job {job_id!r}", is_error=True)
                return _text_result(report_path.read_text(encoding="utf-8"))

            if name == "list_jobs":
                raw_status = arguments.get("status")
                status_filter: JobStatus | None = None
                if raw_status is not None:
                    status_str = str(raw_status)
                    if status_str not in _VALID_STATUSES:
                        return _text_result(f"Invalid status: {status_str!r}", is_error=True)
                    status_filter = cast(JobStatus, status_str)
                jobs = self.store.list_jobs(status_filter)
                return _text_result(
                    [
                        {
                            "job_id": j.job_id,
                            "task_id": j.task_id,
                            "status": j.status,
                            "title": j.title,
                        }
                        for j in jobs
                    ]
                )

            if name == "approve_job":
                job_id = str(arguments["job_id"])
                current = self.store.get(job_id)
                if current.status != "waiting_review":
                    return _text_result(
                        f"Job {job_id!r} is in state {current.status!r}, not waiting_review",
                        is_error=True,
                    )
                reject = bool(arguments.get("reject", False))
                reason = str(arguments.get("reason", ""))
                target: JobStatus = "failed" if reject else "completed"
                updated = self.store.update_status(
                    job_id,
                    target,
                    error=reason or None if reject else None,
                )
                return _text_result({"job_id": updated.job_id, "status": updated.status})

            if name == "render_video":
                storyboard = arguments.get("storyboard")
                storyboard_file = arguments.get("storyboard_file")
                if storyboard is None and storyboard_file is None:
                    return _text_result(
                        "Provide either 'storyboard' or 'storyboard_file'",
                        is_error=True,
                    )
                if storyboard is None:
                    loaded = json.loads(Path(str(storyboard_file)).read_text(encoding="utf-8"))
                    if not isinstance(loaded, dict):
                        return _text_result(
                            "Storyboard file must contain a JSON object",
                            is_error=True,
                        )
                    storyboard = loaded
                elif not isinstance(storyboard, dict):
                    return _text_result("'storyboard' must be a JSON object", is_error=True)
                data = self._remotion_request("POST", "/renders", payload=storyboard)
                return _text_result({"job_id": data.get("job_id"), "status": data.get("status")})

            if name == "get_render_status":
                job_id = str(arguments["job_id"])
                if not _JOB_ID_RE.fullmatch(job_id):
                    return _text_result(f"Invalid job_id: {job_id!r}", is_error=True)
                return _text_result(self._remotion_request("GET", f"/renders/{job_id}"))

            if name == "list_comfyui_workflows":
                return _text_result(list_workflows())

            if name == "run_comfyui_workflow":
                wf_name = arguments.get("workflow_name")
                wf_obj = arguments.get("workflow")
                if wf_name is None and wf_obj is None:
                    return _text_result(
                        "Provide either 'workflow_name' or 'workflow'",
                        is_error=True,
                    )
                if wf_obj is not None:
                    if not isinstance(wf_obj, dict):
                        return _text_result("'workflow' must be a JSON object", is_error=True)
                    workflow = wf_obj
                else:
                    workflow = load_workflow(str(wf_name))

                workflow = apply_workflow_overrides(
                    workflow,
                    prompt=str(arguments["prompt"])
                    if arguments.get("prompt") is not None
                    else None,
                    negative_prompt=(
                        str(arguments["negative_prompt"])
                        if arguments.get("negative_prompt") is not None
                        else None
                    ),
                    seed=int(arguments["seed"]) if arguments.get("seed") is not None else None,
                    steps=int(arguments["steps"]) if arguments.get("steps") is not None else None,
                    width=int(arguments["width"]) if arguments.get("width") is not None else None,
                    height=int(arguments["height"])
                    if arguments.get("height") is not None
                    else None,
                )
                base_router = _validate_loopback_http_url(self.router_url)
                token = os.environ.get("ROUTER_API_KEY", "").strip()
                if is_placeholder_secret(token):
                    return _text_result(
                        "Missing or placeholder required secret environment variable: "
                        "ROUTER_API_KEY",
                        is_error=True,
                    )
                client = ComfyUIClient(
                    f"{base_router}/upstream/comfyui",
                    api_key=token,
                    client=self.http_client,
                )
                prompt_id = client.submit_workflow(workflow)
                if arguments.get("wait"):
                    outputs = client.wait_for_outputs(prompt_id, poll_interval=0.1)
                    return _text_result(
                        {
                            "prompt_id": prompt_id,
                            "status": "completed",
                            "outputs": [
                                {
                                    "filename": o.filename,
                                    "subfolder": o.subfolder,
                                    "type": o.output_type,
                                }
                                for o in outputs
                            ],
                        }
                    )
                return _text_result({"prompt_id": prompt_id, "status": "submitted"})

            return _text_result(f"Unknown tool: {name!r}", is_error=True)
        except (
            FileNotFoundError,
            KeyError,
            ValueError,
            OSError,
            sqlite3.Error,
            httpx.HTTPError,
        ) as exc:
            return _text_result(str(exc), is_error=True)

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one JSON-RPC 2.0 MCP request; return None for notifications."""
        method = message.get("method")
        msg_id = message.get("id")
        if msg_id is None:
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": _MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "home-agent-orchestrator", "version": "0.1.0"},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": _TOOLS}}

        if method == "tools/call":
            params = message.get("params") or {}
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return _rpc_error(msg_id, -32602, "Invalid params")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                return _rpc_error(msg_id, -32602, "Tool arguments must be an object")
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": self.call_tool(params["name"], arguments),
            }

        return _rpc_error(msg_id, -32601, f"Method not found: {method!r}")

    def run_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Serve newline-delimited JSON-RPC 2.0 MCP requests over stdio."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                out_stream.write(json.dumps(_rpc_error(None, -32700, "Parse error")) + "\n")
                out_stream.flush()
                continue
            if not isinstance(message, dict):
                out_stream.write(json.dumps(_rpc_error(None, -32600, "Invalid request")) + "\n")
                out_stream.flush()
                continue
            response = self.handle_message(message)
            if response is not None:
                out_stream.write(json.dumps(response) + "\n")
                out_stream.flush()


def create_mcp_app(store: JobStore) -> FastAPI:
    """Create a loopback-intended FastAPI app exposing POST /mcp with Bearer auth."""
    server = McpServer(store)
    app = FastAPI(title="home-agent-orchestrator MCP Server", version="0.1.0")

    def require_auth(request: Request) -> None:
        expected = os.environ.get("ROUTER_API_KEY", "").strip()
        if is_placeholder_secret(expected):
            raise HTTPException(status_code=503, detail="ROUTER_API_KEY is not configured")
        auth_header = request.headers.get("authorization", "")
        scheme, sep, token = auth_header.partition(" ")
        if not sep or scheme.lower() != "bearer" or not token:
            raise HTTPException(status_code=401, detail="Missing or invalid Bearer token")
        if not hmac.compare_digest(token.strip().encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(status_code=401, detail="Invalid Bearer token")

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "tools": [tool["name"] for tool in _TOOLS]}

    @app.post("/mcp", dependencies=[Depends(require_auth)])
    async def mcp_endpoint(request: Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")
        response = server.handle_message(payload)
        return response if response is not None else {"jsonrpc": "2.0", "result": None}

    return app
