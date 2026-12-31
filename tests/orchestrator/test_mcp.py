"""Tests for the minimal JSON-RPC 2.0 MCP server (stdio and loopback HTTP)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from conftest import REPO_ROOT
from orchestrator import cli as cli_mod
from orchestrator import mcp_server as mcp_server_mod
from orchestrator.cli import app as cli_app
from orchestrator.mcp_server import McpServer, create_mcp_app
from orchestrator.queue import JobStore, TaskSpec


class TestMcpProtocol:
    def test_tools_list(self, tmp_path: Path) -> None:
        """Returns only Milestone 2 orchestration tools."""
        server = McpServer(JobStore(tmp_path / "hao.db", tmp_path / "jobs"))
        resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert resp is not None
        names = {t["name"] for t in resp["result"]["tools"]}
        assert names == {
            "enqueue_task",
            "get_job_status",
            "get_job_report",
            "list_jobs",
            "approve_job",
            "render_video",
            "get_render_status",
            "list_comfyui_workflows",
            "run_comfyui_workflow",
        }

    def test_comfyui_tools(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Lists bundled workflows and submits overridden ComfyUI prompts via loopback router."""
        monkeypatch.setenv("ROUTER_API_KEY", "mcp-comfy-secret")
        captured: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer mcp-comfy-secret"
            if request.method == "POST" and request.url.path == "/upstream/comfyui/prompt":
                body = json.loads(request.content)
                captured.append(body)
                return httpx.Response(200, json={"prompt_id": "cid-42"})
            return httpx.Response(404)

        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            server = McpServer(store, http_client=client)
            listed = server.call_tool("list_comfyui_workflows", {})
            assert listed["isError"] is False
            wf_names = json.loads(listed["content"][0]["text"])
            assert "image/txt2img_basic.json" in wf_names

            run_res = server.call_tool(
                "run_comfyui_workflow",
                {
                    "workflow_name": "image/txt2img_basic.json",
                    "prompt": "sunlit lab",
                    "steps": 10,
                },
            )
            assert run_res["isError"] is False
            assert json.loads(run_res["content"][0]["text"]) == {
                "prompt_id": "cid-42",
                "status": "submitted",
            }
        assert len(captured) == 1
        prompt_obj = captured[0]["prompt"]
        assert isinstance(prompt_obj, dict)
        assert prompt_obj["2"]["inputs"]["text"] == "sunlit lab"
        assert prompt_obj["5"]["inputs"]["steps"] == 10

    def test_remotion_tools(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Submits storyboards and polls render status against the loopback Remotion worker."""
        monkeypatch.setenv("ROUTER_API_KEY", "mcp-remotion-secret")
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer mcp-remotion-secret"
            body = json.loads(request.content) if request.content else None
            calls.append((request.method, request.url.path, body))
            if request.method == "POST" and request.url.path == "/renders":
                return httpx.Response(202, json={"job_id": "ren-abc123", "status": "queued"})
            if request.method == "GET" and request.url.path == "/renders/ren-abc123":
                return httpx.Response(200, json={"job_id": "ren-abc123", "status": "completed"})
            return httpx.Response(404)

        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            server = McpServer(store, http_client=client)
            inline = server.call_tool(
                "render_video",
                {"storyboard": {"title": "Demo", "scenes": [{"title": "S1"}]}},
            )
            assert inline["isError"] is False
            assert json.loads(inline["content"][0]["text"]) == {
                "job_id": "ren-abc123",
                "status": "queued",
            }

            sb_file = tmp_path / "storyboard.json"
            sb_file.write_text('{"title":"FromFile","scenes":[{"title":"F1"}]}', encoding="utf-8")
            from_file = server.call_tool("render_video", {"storyboard_file": str(sb_file)})
            assert from_file["isError"] is False

            status = server.call_tool("get_render_status", {"job_id": "ren-abc123"})
            assert status["isError"] is False
            assert json.loads(status["content"][0]["text"])["status"] == "completed"

            bad_id = server.call_tool("get_render_status", {"job_id": "../evil"})
            assert bad_id["isError"] is True

        assert [c[1] for c in calls] == ["/renders", "/renders", "/renders/ren-abc123"]
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        server_no_key = McpServer(store)
        missing = server_no_key.call_tool("get_render_status", {"job_id": "ren-abc123"})
        assert missing["isError"] is True

    def test_tool_flow(self, tmp_path: Path) -> None:
        """Enqueues, lists, inspects, and approves jobs through MCP tool calls."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        server = McpServer(store)
        task_file = tmp_path / "task.yaml"
        task_file.write_text("id: demo\ntitle: Demo\n", encoding="utf-8")

        enq = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "enqueue_task",
                    "arguments": {"task_file": str(task_file), "job_id": "j1"},
                },
            }
        )
        assert enq is not None and enq["result"]["isError"] is False

        listed = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_jobs", "arguments": {"status": "queued"}},
            }
        )
        assert listed is not None and "j1" in listed["result"]["content"][0]["text"]

        store.update_status("j1", "waiting_review")
        (store.job_dir("j1") / "report.md").write_text("# Done\n", encoding="utf-8")

        approved = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "approve_job", "arguments": {"job_id": "j1"}},
            }
        )
        assert approved is not None and "completed" in approved["result"]["content"][0]["text"]

        report = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "get_job_report", "arguments": {"job_id": "j1"}},
            }
        )
        assert report is not None and "# Done" in report["result"]["content"][0]["text"]

    def test_stdio_loop(self, tmp_path: Path) -> None:
        """Handles newline-delimited JSON-RPC messages and skips notifications."""
        server = McpServer(JobStore(tmp_path / "hao.db", tmp_path / "jobs"))
        stdin = io.StringIO(
            '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            '{"jsonrpc":"2.0","id":7,"method":"ping"}\n'
            "{bad json\n"
        )
        stdout = io.StringIO()
        server.run_stdio(stdin=stdin, stdout=stdout)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        assert len(lines) == 2
        assert lines[0]["id"] == 7 and lines[0]["result"] == {}
        assert lines[1]["error"]["code"] == -32700


class TestMcpHttp:
    async def test_auth_and_tools(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Enforces Bearer auth on POST /mcp and serves unauthenticated /healthz."""
        monkeypatch.setenv("ROUTER_API_KEY", "mcp-secret")
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        store.enqueue(TaskSpec(id="a", title="A"), job_id="ja")
        app = create_mcp_app(store)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4001",
        ) as client:
            assert (await client.get("/healthz")).status_code == 200
            assert (
                await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            ).status_code == 401
            bad_tok = await client.post(
                "/mcp",
                headers=[(b"authorization", b"Bearer caf\xe9")],
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert bad_tok.status_code == 401
            bad_json = await client.post(
                "/mcp",
                headers={"Authorization": "Bearer mcp-secret"},
                content=b"{broken",
            )
            assert bad_json.status_code == 400
            ok = await client.post(
                "/mcp",
                headers={"Authorization": "Bearer mcp-secret"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert ok.status_code == 200
            assert len(ok.json()["result"]["tools"]) == 9


class TestMcpConfiguredListeners:
    def _custom_settings(self, tmp_path: Path) -> Path:
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(
            (REPO_ROOT / "settings.example.yaml")
            .read_text(encoding="utf-8")
            .replace("127.0.0.1:4000", "127.0.0.1:4123")
            .replace("127.0.0.1:3001", "127.0.0.1:3123"),
            encoding="utf-8",
        )
        return settings_file

    def _env_only(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=env-only-key\n", encoding="utf-8")
        return env_file

    def test_stdio_loads_env_and_uses_configured_urls(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Stdio loads .env first and passes configured router/remotion URLs."""
        captured: dict[str, object] = {}

        class FakeServer:
            def __init__(self, _store: object, *, remotion_url: str, router_url: str) -> None:
                captured.update(remotion_url=remotion_url, router_url=router_url)

            def run_stdio(self) -> None:
                captured["key_seen"] = os.environ.get("ROUTER_API_KEY")

        monkeypatch.setattr(cli_mod, "McpServer", FakeServer)
        res = cli_runner.invoke(
            cli_app,
            [
                "mcp",
                "--transport",
                "stdio",
                "--settings",
                str(self._custom_settings(tmp_path)),
                "--env-file",
                str(self._env_only(tmp_path, monkeypatch)),
                "--db",
                str(tmp_path / "hao.db"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
        )
        assert res.exit_code == 0, res.output
        assert captured == {
            "remotion_url": "http://127.0.0.1:3123",
            "router_url": "http://127.0.0.1:4123",
            "key_seen": "env-only-key",
        }

    def test_http_uses_configured_urls_and_env_key(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """HTTP loads .env first and passes configured URLs to create_mcp_app."""
        captured: dict[str, object] = {}

        def fake_create_mcp_app(_store: object, *, remotion_url: str, router_url: str) -> str:
            captured.update(
                remotion_url=remotion_url,
                router_url=router_url,
                key_seen=os.environ.get("ROUTER_API_KEY"),
            )
            return "app"

        monkeypatch.setattr(cli_mod, "create_mcp_app", fake_create_mcp_app)
        monkeypatch.setattr(cli_mod.uvicorn, "run", lambda _app, **_kw: captured.update(ran=True))
        res = cli_runner.invoke(
            cli_app,
            [
                "mcp",
                "--transport",
                "http",
                "--settings",
                str(self._custom_settings(tmp_path)),
                "--env-file",
                str(self._env_only(tmp_path, monkeypatch)),
                "--db",
                str(tmp_path / "hao.db"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
        )
        assert res.exit_code == 0, res.output
        assert captured == {
            "remotion_url": "http://127.0.0.1:3123",
            "router_url": "http://127.0.0.1:4123",
            "key_seen": "env-only-key",
            "ran": True,
        }

    async def test_create_mcp_app_forwards_urls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Real create_mcp_app forwards remotion_url and router_url to McpServer."""
        created: list[McpServer] = []
        real_server = McpServer

        def spy_server(store: JobStore, *, remotion_url: str, router_url: str) -> McpServer:
            srv = real_server(store, remotion_url=remotion_url, router_url=router_url)
            created.append(srv)
            return srv

        monkeypatch.setattr(mcp_server_mod, "McpServer", spy_server)
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        app = create_mcp_app(
            store,
            remotion_url="http://127.0.0.1:3123",
            router_url="http://127.0.0.1:4123",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4001",
        ) as client:
            assert (await client.get("/healthz")).status_code == 200
        assert len(created) == 1
        assert created[0].remotion_url == "http://127.0.0.1:3123"
        assert created[0].router_url == "http://127.0.0.1:4123"

    def test_omitted_missing_default_settings_uses_defaults(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Falls back to loopback defaults when --settings is omitted and absent."""
        captured: dict[str, object] = {}

        class FakeServer:
            def __init__(self, _store: object, *, remotion_url: str, router_url: str) -> None:
                captured.update(remotion_url=remotion_url, router_url=router_url)

            def run_stdio(self) -> None:
                captured["ran"] = True

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(cli_mod, "McpServer", FakeServer)
        res = cli_runner.invoke(
            cli_app,
            [
                "mcp",
                "--transport",
                "stdio",
                "--db",
                str(tmp_path / "hao.db"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
        )
        assert res.exit_code == 0, res.output
        assert captured == {
            "remotion_url": "http://127.0.0.1:3001",
            "router_url": "http://127.0.0.1:4000",
            "ran": True,
        }

    def test_explicit_missing_settings_fails(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
    ) -> None:
        """Fails non-zero when an explicit --settings path does not exist."""
        missing = tmp_path / "does-not-exist.yaml"
        res = cli_runner.invoke(
            cli_app,
            [
                "mcp",
                "--transport",
                "stdio",
                "--settings",
                str(missing),
                "--db",
                str(tmp_path / "hao.db"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
        )
        assert res.exit_code == 1
        assert "not found" in res.output.lower()
        assert not (tmp_path / "hao.db").exists()

    def test_cli_validates_transport_and_host_before_loading(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Rejects invalid transport and non-loopback host before loading env or settings."""
        calls: list[str] = []
        monkeypatch.setattr(cli_mod, "_load_env", lambda _p: calls.append("env"))
        monkeypatch.setattr(cli_mod, "_mcp_service_urls", lambda _p: calls.append("settings"))

        bad_transport = cli_runner.invoke(
            cli_app,
            [
                "mcp",
                "--transport",
                "bogus",
                "--db",
                str(tmp_path / "hao.db"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
        )
        assert bad_transport.exit_code == 1
        assert "Unsupported transport" in bad_transport.output
        assert calls == []
        assert not (tmp_path / "hao.db").exists()

        bad_host = cli_runner.invoke(
            cli_app,
            [
                "mcp",
                "--transport",
                "http",
                "--host",
                "0.0.0.0",
                "--db",
                str(tmp_path / "hao.db"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
        )
        assert bad_host.exit_code == 1
        assert "127.0.0.1" in bad_host.output
        assert calls == []
        assert not (tmp_path / "hao.db").exists()
