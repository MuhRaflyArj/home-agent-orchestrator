"""Tests for ComfyUI manifest, versioned workflows, API client, and CLI checks."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from conftest import REPO_ROOT, make_test_settings
from orchestrator.comfyui import (
    ComfyOutput,
    ComfyUIClient,
    apply_workflow_overrides,
    check_live,
    check_static,
    list_workflows,
    load_custom_nodes_manifest,
    load_workflow,
    main,
)
from orchestrator.config import SettingsConfig


class TestComfyManifestAndWorkflows:
    def test_manifest_valid(self) -> None:
        """Loads modules/comfyui/custom_nodes.yaml and validates pinned refs."""
        manifest = load_custom_nodes_manifest()
        assert manifest["comfyui"]["ref"] == "v0.50.0"
        assert len(manifest["nodes"]) >= 2

    def test_bundled_workflows(self) -> None:
        """Validates all bundled audio, image, and video workflow templates."""
        workflows = list_workflows()
        assert "audio/stable_audio_basic.json" in workflows
        assert "image/txt2img_basic.json" in workflows
        assert "video/wan_t2v_basic.json" in workflows
        lines = check_static()
        assert len(lines) == 2

    def test_apply_overrides(self) -> None:
        """Applies prompt, negative prompt, seed, steps, and dimensions without mutating input."""
        original = load_workflow("image/txt2img_basic.json")
        updated = apply_workflow_overrides(
            original,
            prompt="futuristic workshop",
            negative_prompt="blurry",
            seed=99,
            steps=12,
            width=768,
            height=512,
        )
        assert original["2"]["inputs"]["text"] != "futuristic workshop"
        assert updated["2"]["inputs"]["text"] == "futuristic workshop"
        assert updated["3"]["inputs"]["text"] == "blurry"
        assert updated["4"]["inputs"]["width"] == 768
        assert updated["4"]["inputs"]["height"] == 512
        assert updated["5"]["inputs"]["seed"] == 99
        assert updated["5"]["inputs"]["steps"] == 12

    def test_traversal_rejected(self) -> None:
        """Rejects workflow names that escape modules/comfyui/workflows."""
        with pytest.raises(ValueError, match="escapes"):
            load_workflow("../../custom_nodes.yaml")


class TestComfyClient:
    def test_from_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Builds router-proxied and direct remote ComfyUIClient instances."""
        monkeypatch.setenv("ROUTER_API_KEY", "r-key")
        monkeypatch.setenv("PRIMARY_API_KEY", "p-key")
        settings = make_test_settings()

        proxied = ComfyUIClient.from_settings(settings)
        assert proxied.base_url == "http://127.0.0.1:4000/upstream/comfyui"
        assert proxied.api_key == "r-key"

        remote_data = settings.model_dump()
        remote_data["endpoints"]["remote"] = {
            "base_url": "https://gpu.example.invalid/v1",
            "api_key_env": "REMOTE_COMFY_KEY",
        }
        remote_data["profiles"]["comfyui"] = {
            "endpoint": "remote",
            "path": "/upstream/comfyui",
        }
        monkeypatch.setenv("REMOTE_COMFY_KEY", "rem-key")
        direct = ComfyUIClient.from_settings(
            SettingsConfig.model_validate(remote_data),
            direct=True,
        )
        assert direct.base_url == "https://gpu.example.invalid/upstream/comfyui"
        assert direct.api_key == "rem-key"

    def test_run_workflow(self, tmp_path: Path) -> None:
        """Submits workflow, polls history, downloads output, and saves to output_dir."""

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer comfy-tok"
            if request.method == "GET" and request.url.path == "/upstream/comfyui/system_stats":
                return httpx.Response(200, json={"system": {"os": "posix"}})
            if request.method == "POST" and request.url.path == "/upstream/comfyui/prompt":
                body = json.loads(request.content)
                assert "prompt" in body
                return httpx.Response(200, json={"prompt_id": "pid-1"})
            if request.method == "GET" and request.url.path == "/upstream/comfyui/history/pid-1":
                return httpx.Response(
                    200,
                    json={
                        "pid-1": {
                            "outputs": {
                                "7": {
                                    "images": [
                                        {
                                            "filename": "out.png",
                                            "subfolder": "",
                                            "type": "output",
                                        }
                                    ]
                                }
                            }
                        }
                    },
                )
            if request.method == "GET" and request.url.path == "/upstream/comfyui/view":
                assert request.url.params["filename"] == "out.png"
                return httpx.Response(200, content=b"png-bytes")
            return httpx.Response(404)

        wf = load_workflow("image/txt2img_basic.json")
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            client = ComfyUIClient(
                "http://127.0.0.1:4000/upstream/comfyui",
                api_key="comfy-tok",
                client=http,
            )
            assert "system" in client.system_stats()
            result = client.run_workflow(wf, output_dir=tmp_path, poll_interval=0.0)
        assert result.prompt_id == "pid-1"
        assert result.outputs == [ComfyOutput(filename="out.png")]
        assert result.saved_files == [tmp_path / "out.png"]
        assert (tmp_path / "out.png").read_bytes() == b"png-bytes"

    def test_wait_for_outputs_partial_failure(self) -> None:
        """Reports execution failure promptly instead of accepting partial output."""
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            assert request.url.path == "/upstream/comfyui/history/pid-1"
            calls += 1
            return httpx.Response(
                200,
                json={
                    "pid-1": {
                        "outputs": {
                            "7": {
                                "images": [
                                    {"filename": "partial.png", "subfolder": "", "type": "output"}
                                ]
                            }
                        },
                        "status": {
                            "status_str": "error",
                            "messages": [
                                [
                                    "execution_error",
                                    {
                                        "exception_message": "node 7 exploded",
                                        "node_id": "7",
                                        "node_type": "SaveImage",
                                    },
                                ]
                            ],
                        },
                    }
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            client = ComfyUIClient(
                "http://127.0.0.1:4000/upstream/comfyui", api_key="t", client=http
            )
            with pytest.raises(RuntimeError, match="node 7 exploded"):
                client.wait_for_outputs("pid-1", poll_interval=0.0, timeout=5.0)
        assert calls == 1

    def test_wait_for_outputs_empty_failure(self) -> None:
        """Reports execution failure promptly instead of timing out on empty output."""
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200,
                json={
                    "pid-1": {
                        "outputs": {},
                        "status": {
                            "status_str": "error",
                            "messages": [
                                [
                                    "execution_error",
                                    {"exception_message": "model missing"},
                                ]
                            ],
                        },
                    }
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            client = ComfyUIClient(
                "http://127.0.0.1:4000/upstream/comfyui", api_key="t", client=http
            )
            with pytest.raises(RuntimeError, match="model missing"):
                client.wait_for_outputs("pid-1", poll_interval=0.0, timeout=5.0)
        assert calls == 1

    def test_wait_for_outputs_interrupted_context(self) -> None:
        """Includes event type and node context when execution_interrupted lacks a message."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "pid-1": {
                        "outputs": {},
                        "status": {
                            "status_str": "error",
                            "messages": [
                                [
                                    "execution_interrupted",
                                    {"node_id": "5", "node_type": "KSampler"},
                                ]
                            ],
                        },
                    }
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            client = ComfyUIClient(
                "http://127.0.0.1:4000/upstream/comfyui", api_key="t", client=http
            )
            with pytest.raises(
                RuntimeError,
                match=r"execution_interrupted: node_id=5, node_type=KSampler",
            ):
                client.wait_for_outputs("pid-1", poll_interval=0.0, timeout=5.0)

    def test_wait_for_outputs_malformed_messages(self) -> None:
        """Ignores malformed or null entries in status.messages and still reports real errors."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "pid-1": {
                        "outputs": {
                            "7": {
                                "images": [
                                    {"filename": "ok.png", "subfolder": "", "type": "output"}
                                ]
                            }
                        },
                        "status": {
                            "status_str": "success",
                            "messages": [
                                None,
                                "bad",
                                42,
                                {"type": "execution_error", "data": {"exception_message": "old"}},
                                ["only_one"],
                                ["execution_start", {"prompt_id": "pid-1"}],
                            ],
                        },
                    },
                    "pid-2": {
                        "outputs": {},
                        "status": {
                            "status_str": "error",
                            "messages": [
                                None,
                                "noise",
                                ["execution_error", {"exception_message": "real boom"}],
                            ],
                        },
                    },
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            client = ComfyUIClient(
                "http://127.0.0.1:4000/upstream/comfyui", api_key="t", client=http
            )
            outputs = client.wait_for_outputs("pid-1", poll_interval=0.0, timeout=5.0)
            assert outputs == [ComfyOutput(filename="ok.png")]
            with pytest.raises(RuntimeError, match="real boom"):
                client.wait_for_outputs("pid-2", poll_interval=0.0, timeout=5.0)

    def test_cli_and_live_check(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Runs static CLI check and mocked live 401/200 verification."""
        code = main(["check", "--settings", str(REPO_ROOT / "settings.example.yaml")])
        assert code == 0
        out = capsys.readouterr().out
        assert "manifest custom_nodes.yaml" in out

        def handler(request: httpx.Request) -> httpx.Response:
            if request.headers.get("authorization") != "Bearer tok":
                return httpx.Response(401)
            return httpx.Response(200, json={"system": {}})

        monkeypatch.setenv("ROUTER_API_KEY", "tok")
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            lines = check_live(
                "http://127.0.0.1:4000",
                tmp_path / "missing.env",
                REPO_ROOT / "settings.example.yaml",
                client=http,
            )
        assert len(lines) == 2
        assert "401" in lines[0] and "200" in lines[1]
