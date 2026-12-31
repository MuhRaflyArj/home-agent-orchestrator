"""Tests for the minimal JSON-RPC 2.0 MCP server (stdio and loopback HTTP)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from orchestrator.cli import app as cli_app
from orchestrator.mcp_server import McpServer, create_mcp_app
from orchestrator.queue import JobStore, TaskSpec
from orchestrator.report import write_job_artifacts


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

        waiting = store.update_status("j1", "waiting_review")
        write_job_artifacts(
            store.job_dir("j1"),
            waiting,
            summary="Done work.",
            checks=[("unit", True, "ok")],
        )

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
        assert report is not None
        assert "Status: completed" in report["result"]["content"][0]["text"]
        assert "Done work." in report["result"]["content"][0]["text"]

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

    def test_cli_non_loopback(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Refuses to start MCP HTTP transport on non-loopback host."""
        res = cli_runner.invoke(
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
        assert res.exit_code == 1
        assert "127.0.0.1" in res.output
        assert not (tmp_path / "hao.db").exists()


class TestMcpApproveRefresh:
    def _seed_waiting(self, tmp_path: Path, job_id: str) -> JobStore:
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        store.enqueue(TaskSpec(id="rev", title="Rev"), job_id=job_id)
        waiting = store.update_status(job_id, "waiting_review")
        write_job_artifacts(
            store.job_dir(job_id),
            waiting,
            summary="MCP summary.",
            checks=[("unit", True, "ok")],
        )
        return store

    def test_approve_refreshes_reports(self, tmp_path: Path) -> None:
        """MCP approval updates status.json and report.md while preserving summary and checks."""
        store = self._seed_waiting(tmp_path, "m1")
        server = McpServer(store)
        res = server.call_tool("approve_job", {"job_id": "m1"})
        assert res["isError"] is False
        payload = json.loads((store.job_dir("m1") / "status.json").read_text(encoding="utf-8"))
        assert payload["status"] == "completed"
        assert payload["summary"] == "MCP summary."
        assert payload["checks"] == [{"name": "unit", "passed": True, "output": "ok"}]
        report = (store.job_dir("m1") / "report.md").read_text(encoding="utf-8")
        assert "Status: completed" in report and "MCP summary." in report

    def test_reject_refreshes_reports(self, tmp_path: Path) -> None:
        """MCP rejection updates status.json and report.md while preserving summary and checks."""
        store = self._seed_waiting(tmp_path, "m2")
        server = McpServer(store)
        res = server.call_tool("approve_job", {"job_id": "m2", "reject": True, "reason": "no"})
        assert res["isError"] is False
        payload = json.loads((store.job_dir("m2") / "status.json").read_text(encoding="utf-8"))
        assert payload["status"] == "failed" and payload["error"] == "no"
        assert payload["summary"] == "MCP summary."
        report = (store.job_dir("m2") / "report.md").read_text(encoding="utf-8")
        assert "Status: failed" in report and "MCP summary." in report
