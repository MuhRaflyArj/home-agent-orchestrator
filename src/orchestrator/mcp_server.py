"""Minimal JSON-RPC 2.0 MCP server exposing Milestone 2 orchestration tools."""

from __future__ import annotations

import hmac
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, TextIO, cast, get_args

from fastapi import Depends, FastAPI, HTTPException, Request

from orchestrator.queue import JobStatus, JobStore, load_task_spec

_MCP_PROTOCOL_VERSION = "2024-11-05"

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
]

_VALID_STATUSES = frozenset(get_args(JobStatus))


def _text_result(data: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = data if isinstance(data, str) else json.dumps(data)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _rpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


class McpServer:
    """Minimal MCP server backed by JobStore."""

    def __init__(self, store: JobStore) -> None:
        self.store = store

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

            return _text_result(f"Unknown tool: {name!r}", is_error=True)
        except (FileNotFoundError, KeyError, ValueError, OSError, sqlite3.Error) as exc:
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
        if not expected:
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
