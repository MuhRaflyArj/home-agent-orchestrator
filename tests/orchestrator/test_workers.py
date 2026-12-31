"""Tests for API tool-loop and CLI worker adapters."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from orchestrator.checks import sanitized_env
from orchestrator.queue.models import TaskSpec
from orchestrator.workers import (
    ApiWorkerAdapter,
    CliWorkerAdapter,
    WorkerResult,
    _run_tool,
    build_worker,
)


def _make_task(profile: str = "code-worker") -> TaskSpec:
    return TaskSpec(id="demo", title="Demo task", profile=profile)


def _tool_call_msg(call_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


class _FakeProcess:
    def __init__(self, returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True


class TestApiWorker:
    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://0.0.0.0:4000",
            "http://example.com:4000",
            "https://127.0.0.1:4000",
            "http://127.0.0.1",
            "http://user@127.0.0.1:4000",
        ],
    )
    def test_rejects_non_loopback(self, bad_url: str) -> None:
        """Rejects router URLs that are not strict http://127.0.0.1:<port>."""
        with pytest.raises(ValueError):
            ApiWorkerAdapter(bad_url, "router-secret")

    async def test_direct_answer(self, tmp_path: Path) -> None:
        """Returns the assistant content immediately when no tool calls are made."""
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "done"}}]},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = ApiWorkerAdapter("http://127.0.0.1:4000", "router-secret", http_client=client)
            result = await worker.run(_make_task("custom-profile"), "say done", tmp_path)

        assert result == WorkerResult(ok=True, output="done", turns=1)
        assert len(seen) == 1
        assert seen[0].url.path == "/v1/chat/completions"
        assert seen[0].headers["authorization"] == "Bearer router-secret"
        assert json.loads(seen[0].content)["model"] == "custom-profile"

    async def test_read_write_loop(self, tmp_path: Path) -> None:
        """Executes write_file and read_file tool calls before returning the final answer."""
        payloads: list[dict[str, Any]] = []
        replies = [
            _tool_call_msg("c1", "write_file", {"path": "sub/note.txt", "content": "hello"}),
            _tool_call_msg("c2", "read_file", {"path": "sub/note.txt"}),
            {"role": "assistant", "content": "verified hello"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content))
            msg = replies[len(payloads) - 1]
            return httpx.Response(200, json={"choices": [{"message": msg}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = ApiWorkerAdapter("http://127.0.0.1:4000", "k", http_client=client)
            result = await worker.run(_make_task(), "write and read note", tmp_path)

        assert result == WorkerResult(ok=True, output="verified hello", turns=3)
        assert (tmp_path / "sub" / "note.txt").read_text(encoding="utf-8") == "hello"
        tool_messages = [m for m in payloads[2]["messages"] if m["role"] == "tool"]
        assert tool_messages[-1]["content"] == "hello"

    async def test_path_escape_refused(self, tmp_path: Path) -> None:
        """Refuses read_file, write_file, and run_shell paths outside the workspace."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        outside = tmp_path / "secret.txt"
        outside.write_text("top-secret", encoding="utf-8")

        payloads: list[dict[str, Any]] = []
        replies = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "t1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": "../secret.txt"}),
                        },
                    },
                    {
                        "id": "t2",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"path": "../evil.txt", "content": "bad"}),
                        },
                    },
                    {
                        "id": "t3",
                        "type": "function",
                        "function": {
                            "name": "run_shell",
                            "arguments": json.dumps({"command": "ls", "cwd": ".."}),
                        },
                    },
                ],
            },
            {"role": "assistant", "content": "stopped"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content))
            msg = replies[len(payloads) - 1]
            return httpx.Response(200, json={"choices": [{"message": msg}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = ApiWorkerAdapter(
                "http://127.0.0.1:4000", "k", allow_shell=True, http_client=client
            )
            result = await worker.run(_make_task(), "try escape", workspace)

        assert result.ok is True
        assert not (tmp_path / "evil.txt").exists()
        tool_outputs = [m["content"] for m in payloads[1]["messages"] if m["role"] == "tool"]
        assert len(tool_outputs) == 3
        assert all("escapes workspace" in out for out in tool_outputs)
        assert all("top-secret" not in out for out in tool_outputs)

    async def test_max_turns_cap(self, tmp_path: Path) -> None:
        """Stops and fails cleanly once max_turns is exhausted."""
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            msg = _tool_call_msg(f"c{calls}", "write_file", {"path": "a.txt", "content": "x"})
            return httpx.Response(200, json={"choices": [{"message": msg}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = ApiWorkerAdapter("http://127.0.0.1:4000", "k", max_turns=2, http_client=client)
            result = await worker.run(_make_task(), "loop forever", tmp_path)

        assert calls == 2
        assert result.ok is False
        assert result.turns == 2
        assert "max_turns" in result.output

    async def test_read_file_truncated(self, tmp_path: Path) -> None:
        """Truncates oversized read_file tool output to the configured cap."""
        (tmp_path / "big.txt").write_text("a" * 20_000, encoding="utf-8")
        payloads: list[dict[str, Any]] = []
        replies = [
            _tool_call_msg("c1", "read_file", {"path": "big.txt"}),
            {"role": "assistant", "content": "ok"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": replies[len(payloads) - 1]}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = ApiWorkerAdapter("http://127.0.0.1:4000", "k", http_client=client)
            result = await worker.run(_make_task(), "read big", tmp_path)

        assert result.ok is True
        tool_out = [m["content"] for m in payloads[1]["messages"] if m["role"] == "tool"][0]
        assert tool_out.endswith("...[truncated]")
        assert len(tool_out) < 17_000

    async def test_run_shell_strips_secrets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Drops dummy credentials and keeps PATH before executing run_shell."""
        monkeypatch.setenv("ROUTER_API_KEY", "secret-val")
        monkeypatch.setenv("DB_PASSWORD", "db-dummy")
        monkeypatch.setenv("LANGFUSE_KEY", "trace-dummy")
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        payloads: list[dict[str, Any]] = []
        replies = [
            _tool_call_msg(
                "c1",
                "run_shell",
                {
                    "command": (
                        'test -z "${ROUTER_API_KEY:-}" && test -z "${DB_PASSWORD:-}" '
                        '&& test -z "${LANGFUSE_KEY:-}" && test -n "${PATH:-}" && echo clean'
                    )
                },
            ),
            {"role": "assistant", "content": "done"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": replies[len(payloads) - 1]}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = ApiWorkerAdapter(
                "http://127.0.0.1:4000", "k", allow_shell=True, http_client=client
            )
            result = await worker.run(_make_task(), "check env", tmp_path)

        assert result.ok is True
        tool_out = [m["content"] for m in payloads[1]["messages"] if m["role"] == "tool"][0]
        assert "exit=0" in tool_out
        assert "clean" in tool_out

    @pytest.mark.parametrize(
        "body",
        [
            "not json",
            '["a"]',
            '{"choices": "bad"}',
            '{"choices": [{"message": {"tool_calls": "bad"}}]}',
        ],
    )
    async def test_malformed_json(self, tmp_path: Path, body: str) -> None:
        """Fails cleanly when router returns HTTP 200 with malformed payload shape."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = ApiWorkerAdapter("http://127.0.0.1:4000", "k", http_client=client)
            result = await worker.run(_make_task(), "hi", tmp_path)

        assert result.ok is False
        assert "Invalid router response" in result.output

    async def test_run_shell_omitted_and_rejected_when_disabled(self, tmp_path: Path) -> None:
        """Omits run_shell from tools payload and rejects unsolicited calls when disabled."""
        marker = tmp_path / "ran.txt"
        payloads: list[dict[str, Any]] = []
        replies = [
            _tool_call_msg("c1", "run_shell", {"command": f"echo pwned > {marker.name}"}),
            {"role": "assistant", "content": "done"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": replies[len(payloads) - 1]}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = ApiWorkerAdapter("http://127.0.0.1:4000", "k", http_client=client)
            result = await worker.run(_make_task(), "try shell", tmp_path)

        assert result.ok is True
        tool_names = [spec["function"]["name"] for spec in payloads[0]["tools"]]
        assert "run_shell" not in tool_names
        assert set(tool_names) == {"read_file", "write_file"}
        tool_out = [m["content"] for m in payloads[1]["messages"] if m["role"] == "tool"][0]
        assert "allow_shell" in tool_out
        assert not marker.exists()

    def test_build_worker(self) -> None:
        """Constructs API adapter by default and requires allow_shell=True for CLI workers."""
        assert isinstance(build_worker("api", "http://127.0.0.1:4000", "k"), ApiWorkerAdapter)
        with pytest.raises(ValueError, match="allow_shell"):
            build_worker("opencode", "http://127.0.0.1:4000", "k")
        with pytest.raises(ValueError, match="allow_shell"):
            build_worker("hermes", "http://127.0.0.1:4000", "k")
        opencode = build_worker("opencode", "http://127.0.0.1:4000", "k", allow_shell=True)
        hermes = build_worker("hermes", "http://127.0.0.1:4000", "k", allow_shell=True)
        assert isinstance(opencode, CliWorkerAdapter) and opencode.binary == "opencode"
        assert isinstance(hermes, CliWorkerAdapter) and hermes.binary == "hermes"


class TestCliWorker:
    async def test_missing_binary(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns a failed WorkerResult when the CLI binary is not on PATH."""
        monkeypatch.setattr("orchestrator.workers.shutil.which", lambda _name: None)
        worker = CliWorkerAdapter("opencode")
        result = await worker.run(_make_task(), "do work", tmp_path)

        assert result.ok is False
        assert "opencode" in result.output

    async def test_pass(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns ok=True with combined output when the subprocess exits zero."""
        recorded: dict[str, Any] = {}

        async def fake_exec(*cmd: str, **kwargs: Any) -> _FakeProcess:
            recorded["cmd"] = cmd
            recorded["cwd"] = kwargs["cwd"]
            recorded["env"] = kwargs["env"]
            recorded["start_new_session"] = kwargs["start_new_session"]
            return _FakeProcess(0, stdout=b"all good\n", stderr=b"")

        monkeypatch.setenv("ROUTER_API_KEY", "secret-val")
        monkeypatch.setenv("DB_PASSWORD", "db-dummy")
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        monkeypatch.setattr("orchestrator.workers.shutil.which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr("orchestrator.workers.asyncio.create_subprocess_exec", fake_exec)

        worker = CliWorkerAdapter("hermes")
        result = await worker.run(_make_task(), "fix bug", tmp_path)

        assert result == WorkerResult(ok=True, output="all good", turns=1)
        assert recorded["cmd"] == ("/usr/bin/hermes", "--", "fix bug")
        assert recorded["cwd"] == tmp_path
        assert "ROUTER_API_KEY" not in recorded["env"]
        assert "DB_PASSWORD" not in recorded["env"]
        assert recorded["env"].get("PATH") == "/usr/bin:/bin"
        assert recorded["start_new_session"] is True

    async def test_nonzero_exit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns ok=False with stderr output when the subprocess exits non-zero."""

        async def fake_exec(*_cmd: str, **_kwargs: Any) -> _FakeProcess:
            return _FakeProcess(2, stdout=b"", stderr=b"failed hard\n")

        monkeypatch.setattr("orchestrator.workers.shutil.which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr("orchestrator.workers.asyncio.create_subprocess_exec", fake_exec)

        worker = CliWorkerAdapter("opencode")
        result = await worker.run(_make_task(), "fix bug", tmp_path)

        assert result == WorkerResult(ok=False, output="failed hard", turns=1)


class TestShellAllowlist:
    async def test_run_shell_disabled_by_default(self, tmp_path: Path) -> None:
        """run_shell is blocked unless allow_shell is explicitly enabled."""
        out = await _run_tool("run_shell", '{"command": "echo hi"}', tmp_path)
        assert "allow_shell" in out
        out = await _run_tool("run_shell", '{"command": "echo hi"}', tmp_path, allow_shell=True)
        assert "exit=0" in out

    def test_env_allowlist(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Child env keeps only allowlisted vars, dropping dummy credentials."""
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        monkeypatch.setenv("DB_PASSWORD", "db-dummy")
        monkeypatch.setenv("LANGFUSE_KEY", "trace-dummy")
        env = sanitized_env()
        assert env.get("PATH") == "/usr/bin:/bin"
        assert "DB_PASSWORD" not in env and "LANGFUSE_KEY" not in env
