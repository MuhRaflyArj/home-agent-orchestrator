"""Tests for the unified healthcheck runner and cross-module end-to-end flow."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from conftest import REPO_ROOT, make_test_settings
from orchestrator.healthcheck import main, run_healthcheck
from orchestrator.mcp_server import McpServer
from orchestrator.queue import JobStore
from router.app import create_app


class TestHealthcheckStatic:
    def test_static_text_and_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Runs static healthcheck against settings.example.yaml in text and JSON modes."""
        code = main(["--settings", str(REPO_ROOT / "settings.example.yaml")])
        out = capsys.readouterr().out
        assert code == 0, out
        for section in ("config", "host", "router", "apps", "remotion", "comfyui"):
            assert section in out

        jcode = main(["--settings", str(REPO_ROOT / "settings.example.yaml"), "--json"])
        jout = capsys.readouterr().out
        assert jcode == 0, jout
        payload = json.loads(jout)
        assert payload["ok"] is True
        by_name = {item["name"]: item for item in payload["checks"]}
        assert set(by_name.keys()) == {"config", "host", "router", "apps", "remotion", "comfyui"}
        assert by_name["remotion"]["status"] == "SKIP"
        assert by_name["comfyui"]["status"] == "SKIP"


class TestHealthcheckLiveAndE2E:
    def test_live_and_comfyui_checks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Verifies live router, Remotion, and ComfyUI probes and rejects bad hosts."""
        monkeypatch.setenv("ROUTER_API_KEY", "hc-secret")

        def ok_handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("authorization")
            if request.url.path == "/healthz":
                return httpx.Response(200, json={"status": "ok"})
            if request.url.path == "/v1/models":
                if auth != "Bearer hc-secret":
                    return httpx.Response(401)
                return httpx.Response(200, json={"data": [{"id": "chat-default"}]})
            if request.url.path == "/renders":
                if auth != "Bearer hc-secret":
                    return httpx.Response(401)
                return httpx.Response(200, json={"jobs": []})
            if request.url.path == "/upstream/comfyui/system_stats":
                if auth != "Bearer hc-secret":
                    return httpx.Response(401)
                return httpx.Response(200, json={"system": {}})
            return httpx.Response(404)

        data = yaml.safe_load((REPO_ROOT / "settings.example.yaml").read_text(encoding="utf-8"))
        data["modules"]["remotion"]["enabled"] = True
        data["modules"]["comfyui"]["enabled"] = True
        enabled = tmp_path / "settings-enabled.yaml"
        enabled.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        with httpx.Client(transport=httpx.MockTransport(ok_handler)) as http:
            checks = run_healthcheck(
                enabled,
                tmp_path / "missing.env",
                live=True,
                live_comfyui=True,
                http_client=http,
            )
        by_name = {c.name: c for c in checks}
        assert by_name["router"].status == "PASS"
        assert by_name["remotion"].status == "PASS"
        assert by_name["comfyui"].status == "PASS"

        bad_host = run_healthcheck(
            enabled,
            tmp_path / "missing.env",
            live=True,
            router_url="http://0.0.0.0:4000",
            remotion_url="http://0.0.0.0:3001",
        )
        bad_map = {c.name: c for c in bad_host}
        assert bad_map["router"].status == "FAIL"
        assert bad_map["remotion"].status == "FAIL"

    async def test_e2e_router_and_mcp(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Wires settings, router ASGI app, and MCP tools together with mocked upstream."""
        monkeypatch.setenv("ROUTER_API_KEY", "e2e-secret")
        monkeypatch.setenv("PRIMARY_API_KEY", "upstream-secret")

        def upstream_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/upstream/comfyui/prompt":
                return httpx.Response(200, json={"prompt_id": "e2e-comfy-1"})
            return httpx.Response(200, json={"ok": True})

        settings = make_test_settings()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(upstream_handler)
        ) as router_http:
            app = create_app(settings, http_client=router_http)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:4000",
            ) as asgi_client:
                hz = await asgi_client.get("/healthz")
                assert hz.status_code == 200
                comfy_resp = await asgi_client.post(
                    "/upstream/comfyui/prompt",
                    headers={"Authorization": "Bearer e2e-secret"},
                    json={"prompt": {}},
                )
                assert comfy_resp.status_code == 200
                assert comfy_resp.json()["prompt_id"] == "e2e-comfy-1"

        def mcp_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/upstream/comfyui/prompt":
                return httpx.Response(200, json={"prompt_id": "e2e-comfy-1"})
            if request.url.path == "/renders":
                return httpx.Response(202, json={"job_id": "ren-e2e", "status": "queued"})
            if request.url.path == "/renders/ren-e2e":
                return httpx.Response(200, json={"job_id": "ren-e2e", "status": "completed"})
            return httpx.Response(404)

        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        task_file = tmp_path / "task.yaml"
        task_file.write_text("id: e2e\ntitle: E2E Task\n", encoding="utf-8")
        with httpx.Client(transport=httpx.MockTransport(mcp_handler)) as mcp_http:
            server = McpServer(store, http_client=mcp_http)
            assert (
                server.call_tool("enqueue_task", {"task_file": str(task_file)})["isError"] is False
            )
            wfs = json.loads(server.call_tool("list_comfyui_workflows", {})["content"][0]["text"])
            assert len(wfs) >= 3
            comfy_job = server.call_tool(
                "run_comfyui_workflow",
                {"workflow_name": "image/txt2img_basic.json", "prompt": "e2e test"},
            )
            assert comfy_job["isError"] is False
            rem_job = server.call_tool(
                "render_video",
                {"storyboard": {"title": "E2E", "scenes": [{"title": "S1"}]}},
            )
            assert rem_job["isError"] is False
            rem_status = server.call_tool("get_render_status", {"job_id": "ren-e2e"})
            assert json.loads(rem_status["content"][0]["text"])["status"] == "completed"
