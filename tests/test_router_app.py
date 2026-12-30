"""Integration tests for the loopback FastAPI Model Router."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from orchestrator.cli import app as cli_app
from orchestrator.config import SettingsConfig
from router.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


def _make_settings() -> SettingsConfig:
    return SettingsConfig.model_validate(
        {
            "endpoints": {
                "primary": {
                    "base_url": "http://127.0.0.1:8080/v1",
                    "api_key_env": "PRIMARY_API_KEY",
                },
                "openrouter": {
                    "base_url": "https://openrouter.ai/api/v1",
                    "api_key_env": "OPENROUTER_API_KEY",
                },
            },
            "profiles": {
                "chat-default": {"endpoint": "primary", "model": "muse-glimmer-30b"},
                "supervisor": {"endpoint": "primary", "model": "muse-glimmer-30b"},
                "cloud": {"endpoint": "openrouter", "model": "anthropic/claude-sonnet-4"},
                "embeddings": {"endpoint": "primary", "model": "qwen3-vl-embedding-2b"},
                "rerank": {"endpoint": "primary", "model": "qwen3-reranker-4b"},
                "decision-gate": {"endpoint": "primary", "model": "onejev-9b"},
                "tts": {"endpoint": "primary", "model": "qwen3-tts"},
                "stt": {"endpoint": "primary", "model": "faster-whisper-large-v3-turbo"},
                "image": {"endpoint": "primary", "model": "flux"},
                "comfyui": {"endpoint": "primary", "path": "/upstream/comfyui"},
            },
        }
    )


def _set_keys(monkeypatch: pytest.MonkeyPatch, router_key: str | None = "router-secret") -> None:
    if router_key is None:
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
    else:
        monkeypatch.setenv("ROUTER_API_KEY", router_key)
    monkeypatch.setenv("PRIMARY_API_KEY", "primary-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")


class TestRouterAuth:
    async def test_healthz(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Serves unauthenticated health status with endpoint and profile names."""
        _set_keys(monkeypatch)
        app = create_app(
            _make_settings(),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4000",
        ) as client:
            resp = await client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert "primary" in resp.json()["endpoints"]

    async def test_missing_or_bad_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Rejects missing or wrong Bearer tokens with 401."""
        _set_keys(monkeypatch)
        app = create_app(
            _make_settings(),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4000",
        ) as client:
            assert (await client.get("/v1/models")).status_code == 401
            bad = await client.get("/v1/models", headers={"Authorization": "Bearer wrong"})
            assert bad.status_code == 401

    async def test_unconfigured_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns 503 when ROUTER_API_KEY is not configured."""
        _set_keys(monkeypatch, router_key=None)
        app = create_app(
            _make_settings(),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4000",
        ) as client:
            resp = await client.get("/v1/models", headers={"Authorization": "Bearer anything"})
        assert resp.status_code == 503

    async def test_models_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Lists all registered logical profiles when authenticated."""
        _set_keys(monkeypatch)
        app = create_app(
            _make_settings(),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4000",
        ) as client:
            resp = await client.get("/v1/models", headers={"Authorization": "Bearer router-secret"})
        assert resp.status_code == 200
        ids = {item["id"] for item in resp.json()["data"]}
        assert {"chat-default", "supervisor", "cloud", "comfyui"}.issubset(ids)


class TestRouterRoutes:
    async def test_chat_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Forwards non-streaming chat completion with rewritten upstream model."""
        _set_keys(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["model"] == "muse-glimmer-30b"
            assert request.headers["authorization"] == "Bearer primary-key"
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            )

        app = create_app(
            _make_settings(),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4000",
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer router-secret"},
                json={"model": "chat-default", "messages": [{"role": "user", "content": "hi"}]},
            )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "ok"

    async def test_chat_stream(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Streams raw SSE chunks through for stream=True requests."""
        _set_keys(monkeypatch)
        sse = b'data: {"id":"1","choices":[{"delta":{"content":"chunk"}}]}\n\ndata: [DONE]\n\n'

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["stream"] is True
            assert body["model"] == "anthropic/claude-sonnet-4"
            return httpx.Response(
                200,
                content=sse,
                headers={"content-type": "text/event-stream"},
            )

        app = create_app(
            _make_settings(),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4000",
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer router-secret"},
                json={"model": "cloud", "stream": True, "messages": []},
            )
        assert resp.status_code == 200
        assert resp.content == sse

    async def test_all_passthrough_routes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Routes embeddings, rerank, systemone, audio, image, and comfyui requests."""
        _set_keys(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/v1/audio/speech"):
                return httpx.Response(200, content=b"WAV", headers={"content-type": "audio/wav"})
            if url.endswith("/v1/audio/transcriptions"):
                return httpx.Response(200, json={"text": "hello"})
            if url.endswith("/upstream/comfyui/system_stats"):
                return httpx.Response(200, json={"devices": []})
            return httpx.Response(200, json={"ok": True})

        app = create_app(
            _make_settings(),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        headers = {"Authorization": "Bearer router-secret"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4000",
        ) as client:
            assert (
                await client.post("/v1/embeddings", headers=headers, json={"input": "a"})
            ).status_code == 200
            assert (
                await client.post("/v1/rerank", headers=headers, json={"query": "q"})
            ).status_code == 200
            assert (
                await client.post("/v1/systemone", headers=headers, json={"questions": []})
            ).status_code == 200
            tts = await client.post("/v1/audio/speech", headers=headers, json={"input": "hi"})
            assert tts.status_code == 200 and tts.content == b"WAV"
            stt = await client.post(
                "/v1/audio/transcriptions",
                headers=headers,
                files={"file": ("clip.wav", b"123", "audio/wav")},
            )
            assert stt.status_code == 200 and stt.json()["text"] == "hello"
            assert (
                await client.post("/v1/images/generations", headers=headers, json={"prompt": "cat"})
            ).status_code == 200
            comfy = await client.get("/upstream/comfyui/system_stats", headers=headers)
            assert comfy.status_code == 200 and comfy.json() == {"devices": []}

    async def test_unknown_profile(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns 404 when a request specifies an unknown profile name."""
        _set_keys(monkeypatch)
        app = create_app(
            _make_settings(),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={}))
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4000",
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer router-secret"},
                json={"model": "missing", "messages": []},
            )
        assert resp.status_code == 404

    async def test_no_silent_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns 502 without retrying another endpoint when upstream fails."""
        _set_keys(monkeypatch)
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            raise httpx.ConnectError("offline")

        app = create_app(
            _make_settings(),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:4000",
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer router-secret"},
                json={"model": "chat-default", "messages": []},
            )
        assert resp.status_code == 502
        assert len(calls) == 1


class TestRouterCli:
    def test_rejects_non_loopback(self) -> None:
        """Refuses to start when host is not 127.0.0.1."""
        result = runner.invoke(
            cli_app,
            ["router", "--host", "0.0.0.0", "--settings", str(REPO_ROOT / "settings.example.yaml")],
        )
        assert result.exit_code == 1
        assert "127.0.0.1" in result.output

    def test_rejects_missing_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Refuses to start when ROUTER_API_KEY is unset."""
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        result = runner.invoke(
            cli_app,
            [
                "router",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(env_file),
            ],
        )
        assert result.exit_code == 1
        assert "ROUTER_API_KEY" in result.output
