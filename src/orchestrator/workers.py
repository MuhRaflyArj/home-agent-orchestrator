"""Workspace-confined API tool-loop and external CLI worker adapters.

Note: a working directory confines relative paths only. Shell processes run
as the current user with full filesystem access, so cwd is not isolation;
shell access is therefore explicit (allow_shell) and env is allowlisted.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

import httpx

from orchestrator.config import parse_loopback_listen
from orchestrator.queue.models import TaskSpec, WorkerKind

CliBinary = Literal["opencode", "hermes"]

_SHELL_TIMEOUT_SECONDS = 120
_MAX_OUTPUT_CHARS = 16_000
# Only these parent vars are inherited by subprocesses by default; all
# secrets and other parent vars (e.g. DB passwords, tracing keys) are dropped.
_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "SHELL")


def _sanitized_env() -> dict[str, str]:
    return {name: os.environ[name] for name in _ENV_ALLOWLIST if name in os.environ}


async def _wait_for_group(
    proc: asyncio.subprocess.Process,
    timeout_seconds: int,
) -> tuple[bytes, bytes] | None:
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.communicate(), timeout=5)
        return None


_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a UTF-8 text file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write a UTF-8 text file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": (
                "Run a shell command as the current user. The working directory "
                "is not isolation: the command can access the full filesystem."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "cwd": {"type": "string"},
                },
                "required": ["command"],
            },
        },
    },
]


@dataclass(frozen=True, slots=True)
class WorkerResult:
    """Outcome returned by a worker adapter run."""

    ok: bool
    output: str
    turns: int = 1


class WorkerAdapter(Protocol):
    """Protocol implemented by all task worker backends."""

    async def run(self, task: TaskSpec, prompt: str, cwd: Path) -> WorkerResult:
        """Execute a task prompt inside the given workspace directory."""
        ...


def _resolve_in_workspace(cwd: Path, rel_path: str) -> Path:
    """Resolve rel_path inside cwd and raise ValueError if it escapes."""
    root = cwd.resolve()
    target = (root / rel_path).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"Path escapes workspace: {rel_path!r}")
    return target


def _validate_router_url(router_url: str) -> str:
    """Validate that router_url strictly targets http://127.0.0.1:<port>."""
    parsed = urlparse(router_url.strip())
    if parsed.scheme != "http":
        raise ValueError(f"Router URL must use http://127.0.0.1:<port>, got {router_url!r}")
    host, port = parse_loopback_listen(parsed.netloc)
    return f"http://{host}:{port}"


def _format_streams(stdout: bytes, stderr: bytes) -> str:
    """Combine decoded stdout and stderr into a single capped string."""
    parts = [
        chunk.decode("utf-8", errors="replace").strip()
        for chunk in (stdout, stderr)
        if chunk.strip()
    ]
    text = "\n".join(parts)
    if len(text) > _MAX_OUTPUT_CHARS:
        return text[:_MAX_OUTPUT_CHARS] + "\n...[truncated]"
    return text


async def _run_tool(name: str, raw_args: str, cwd: Path, *, allow_shell: bool = False) -> str:
    """Execute one tool call; run_shell requires explicit allow_shell for trusted tasks."""
    try:
        args = json.loads(raw_args) if raw_args else {}
    except json.JSONDecodeError as exc:
        return f"error: invalid JSON arguments: {exc}"
    if not isinstance(args, dict):
        return "error: tool arguments must be a JSON object"

    try:
        if name == "read_file":
            rel_path = args.get("path")
            if not isinstance(rel_path, str) or not rel_path:
                return "error: read_file requires non-empty string path"
            target = _resolve_in_workspace(cwd, rel_path)
            if not target.is_file():
                return f"error: file not found: {rel_path}"
            text = target.read_text(encoding="utf-8")
            if len(text) > _MAX_OUTPUT_CHARS:
                return text[:_MAX_OUTPUT_CHARS] + "\n...[truncated]"
            return text

        if name == "write_file":
            rel_path = args.get("path")
            content = args.get("content")
            if not isinstance(rel_path, str) or not rel_path or not isinstance(content, str):
                return "error: write_file requires string path and content"
            target = _resolve_in_workspace(cwd, rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"wrote {len(content)} chars to {rel_path}"

        if name == "run_shell":
            if not allow_shell:
                return "error: run_shell disabled; enable allow_shell for trusted tasks"
            command = args.get("command")
            sub_cwd = args.get("cwd", ".")
            if not isinstance(command, str) or not command:
                return "error: run_shell requires non-empty string command"
            if not isinstance(sub_cwd, str) or not sub_cwd:
                return "error: run_shell cwd must be a non-empty string"
            target_cwd = _resolve_in_workspace(cwd, sub_cwd)
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=target_cwd,
                env=_sanitized_env(),
                start_new_session=True,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            output = await _wait_for_group(proc, _SHELL_TIMEOUT_SECONDS)
            if output is None:
                return f"error: shell command timed out after {_SHELL_TIMEOUT_SECONDS}s"
            stdout, stderr = output
            combined = _format_streams(stdout, stderr)
            prefix = f"exit={proc.returncode}"
            return f"{prefix}\n{combined}" if combined else prefix

        return f"error: unknown tool {name!r}"
    except (ValueError, OSError) as exc:
        return f"error: {exc}"


class ApiWorkerAdapter:
    """OpenAI chat-completions tool loop routed through the loopback Model Router."""

    def __init__(
        self,
        router_url: str,
        api_key: str,
        *,
        max_turns: int = 6,
        allow_shell: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if max_turns < 1:
            raise ValueError(f"max_turns must be >= 1, got {max_turns}")
        self.router_url = _validate_router_url(router_url)
        self.api_key = api_key
        self.max_turns = max_turns
        self.allow_shell = allow_shell
        self._http_client = http_client

    async def _execute_loop(
        self,
        client: httpx.AsyncClient,
        task: TaskSpec,
        prompt: str,
        cwd: Path,
    ) -> WorkerResult:
        url = f"{self.router_url}/v1/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    f"You are executing task {task.id}: {task.title}. "
                    "Use workspace tools to complete the task, then summarize the result."
                ),
            },
            {"role": "user", "content": prompt},
        ]

        for turn in range(1, self.max_turns + 1):
            tools = (
                _TOOL_SPECS
                if self.allow_shell
                else [spec for spec in _TOOL_SPECS if spec["function"]["name"] != "run_shell"]
            )
            payload = {
                "model": task.profile,
                "messages": messages,
                "tools": tools,
            }
            try:
                resp = await client.post(url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                return WorkerResult(ok=False, output=f"Router request failed: {exc}", turns=turn)

            if resp.status_code != 200:
                return WorkerResult(
                    ok=False,
                    output=f"Router returned HTTP {resp.status_code}: {resp.text}",
                    turns=turn,
                )

            try:
                data = resp.json()
            except ValueError as exc:
                return WorkerResult(
                    ok=False,
                    output=f"Invalid router response: {exc}",
                    turns=turn,
                )

            if not isinstance(data, dict):
                return WorkerResult(
                    ok=False,
                    output="Invalid router response: body must be an object",
                    turns=turn,
                )
            choices = data.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                return WorkerResult(
                    ok=False,
                    output="Invalid router response: choices must be a non-empty list",
                    turns=turn,
                )
            message = choices[0].get("message")
            if not isinstance(message, dict):
                return WorkerResult(
                    ok=False,
                    output="Invalid router response: message must be an object",
                    turns=turn,
                )

            raw_tool_calls = message.get("tool_calls")
            if raw_tool_calls is None:
                tool_calls: list[Any] = []
            elif isinstance(raw_tool_calls, list):
                tool_calls = raw_tool_calls
            else:
                return WorkerResult(
                    ok=False,
                    output="Invalid router response: tool_calls must be a list",
                    turns=turn,
                )
            if not tool_calls:
                return WorkerResult(
                    ok=True,
                    output=str(message.get("content") or ""),
                    turns=turn,
                )

            messages.append(message)
            for call in tool_calls:
                if not isinstance(call, dict):
                    return WorkerResult(
                        ok=False,
                        output="Invalid router response: tool call must be an object",
                        turns=turn,
                    )
                call_id = str(call.get("id") or "")
                fn = call.get("function")
                if fn is None:
                    fn = {}
                elif not isinstance(fn, dict):
                    return WorkerResult(
                        ok=False,
                        output="Invalid router response: function must be an object",
                        turns=turn,
                    )
                fn_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                arg_text = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {})
                tool_output = await _run_tool(fn_name, arg_text, cwd, allow_shell=self.allow_shell)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": tool_output,
                    }
                )

        return WorkerResult(
            ok=False,
            output=f"Reached max_turns ({self.max_turns}) without final response",
            turns=self.max_turns,
        )

    async def run(self, task: TaskSpec, prompt: str, cwd: Path) -> WorkerResult:
        """Run the bounded chat-completions tool loop inside cwd."""
        if self._http_client is not None:
            return await self._execute_loop(self._http_client, task, prompt, cwd)
        async with httpx.AsyncClient(timeout=120.0) as client:
            return await self._execute_loop(client, task, prompt, cwd)


class CliWorkerAdapter:
    """Subprocess adapter for external opencode and hermes CLI workers."""

    def __init__(self, binary: CliBinary, *, timeout_seconds: int = 300) -> None:
        if timeout_seconds < 1:
            raise ValueError(f"timeout_seconds must be >= 1, got {timeout_seconds}")
        self.binary = binary
        self.timeout_seconds = timeout_seconds

    async def run(self, task: TaskSpec, prompt: str, cwd: Path) -> WorkerResult:
        """Invoke the configured CLI binary in cwd with a timeout."""
        resolved = shutil.which(self.binary)
        if not resolved:
            return WorkerResult(ok=False, output=f"CLI worker binary not found: {self.binary}")

        try:
            proc = await asyncio.create_subprocess_exec(
                resolved,
                "--",
                prompt,
                cwd=cwd,
                env=_sanitized_env(),
                start_new_session=True,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            return WorkerResult(ok=False, output=f"Failed to start {self.binary}: {exc}")

        waited = await _wait_for_group(proc, self.timeout_seconds)
        if waited is None:
            return WorkerResult(
                ok=False,
                output=f"{self.binary} timed out after {self.timeout_seconds}s",
            )
        stdout, stderr = waited

        output = _format_streams(stdout, stderr)
        return WorkerResult(ok=proc.returncode == 0, output=output)


def build_worker(
    kind: WorkerKind, router_url: str, api_key: str, *, allow_shell: bool = False
) -> WorkerAdapter:
    """Construct the worker adapter matching the requested kind."""
    if kind == "api":
        return ApiWorkerAdapter(router_url, api_key, allow_shell=allow_shell)
    if kind == "opencode":
        return CliWorkerAdapter("opencode")
    if kind == "hermes":
        return CliWorkerAdapter("hermes")
    raise ValueError(f"Unsupported worker kind: {kind!r}")
