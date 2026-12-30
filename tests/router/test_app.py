"""Integration tests for the loopback FastAPI Model Router."""

from __future__ import annotations

import json

import httpx
import pytest

from conftest import make_router_client, set_router_env


class TestRouterAuth:
    async def test_healthz(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Serves unauthenticated health status with endpoint and profile names."""
        set_router_env(monkeypatch)
        async with make_router_client(lambda _r: httpx.Response(200, json={})) as client:
            resp = await client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert "primary" in resp.json()["endpoints"]

    async def test_missing_or_bad_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Rejects missing or wrong Bearer tokens with 401."""
        set_router_env(monkeypatch)
        async with make_router_client(lambda _r: httpx.Response(200, json={})) as client:
            assert (await client.get("/v1/models")).status_code == 401
            bad = await client.get("/v1/models", headers={"Authorization": "Bearer wrong"})
            assert bad.status_code == 401

    async def test_unconfigured_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns 503 when ROUTER_API_KEY is not configured."""
        set_router_env(monkeypatch, router_key=None)
        async with make_router_client(lambda _r: httpx.Response(200, json={})) as client:
            resp = await client.get("/v1/models", headers={"Authorization": "Bearer anything"})
        assert resp.status_code == 503

    async def test_models_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Lists all registered logical profiles when authenticated."""
        set_router_env(monkeypatch)
        async with make_router_client(lambda _r: httpx.Response(200, json={})) as client:
            resp = await client.get("/v1/models", headers={"Authorization": "Bearer router-secret"})
        assert resp.status_code == 200
        ids = {item["id"] for item in resp.json()["data"]}
        assert {"chat-default", "supervisor", "cloud", "comfyui"}.issubset(ids)


class TestRouterRoutes:
    async def test_chat_json(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Forwards non-streaming chat completion with rewritten upstream model."""
        set_router_env(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["model"] == "muse-glimmer-30b"
            assert request.headers["authorization"] == "Bearer primary-key"
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            )

        async with make_router_client(handler) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer router-secret"},
                json={"model": "chat-default", "messages": [{"role": "user", "content": "hi"}]},
            )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "ok"

    async def test_chat_stream(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Streams raw SSE chunks through for stream=True requests."""
        set_router_env(monkeypatch)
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

        async with make_router_client(handler) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer router-secret"},
                json={"model": "cloud", "stream": True, "messages": []},
            )
        assert resp.status_code == 200
        assert resp.content == sse

    async def test_all_passthrough_routes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Routes embeddings, rerank, systemone, audio, image, and comfyui requests."""
        set_router_env(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/v1/audio/speech"):
                return httpx.Response(200, content=b"WAV", headers={"content-type": "audio/wav"})
            if url.endswith("/v1/audio/transcriptions"):
                return httpx.Response(200, json={"text": "hello"})
            if url.endswith("/upstream/comfyui/system_stats"):
                return httpx.Response(200, json={"devices": []})
            return httpx.Response(200, json={"ok": True})

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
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

    async def test_transcriptions_repeated_fields(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Preserves repeated multipart fields and skips extra file uploads."""
        set_router_env(monkeypatch)
        seen_body = b""

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal seen_body
            seen_body = request.content
            return httpx.Response(200, json={"text": "hello"})

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
            resp = await client.post(
                "/v1/audio/transcriptions",
                headers=headers,
                data={
                    "model": "stt",
                    "timestamp_granularities[]": ["word", "segment"],
                },
                files=[
                    ("file", ("clip.wav", b"123", "audio/wav")),
                    ("extra", ("ignored.txt", b"abc", "text/plain")),
                ],
            )
        assert resp.status_code == 200
        assert seen_body.count(b'name="timestamp_granularities[]"') == 2
        assert b"word" in seen_body
        assert b"segment" in seen_body
        assert b'name="extra"' not in seen_body
        assert b"ignored.txt" not in seen_body

    async def test_unknown_profile(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns 404 when a request specifies an unknown profile name."""
        set_router_env(monkeypatch)
        async with make_router_client(lambda _r: httpx.Response(200, json={})) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer router-secret"},
                json={"model": "missing", "messages": []},
            )
        assert resp.status_code == 404

    async def test_no_silent_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns 502 without retrying another endpoint when upstream fails."""
        set_router_env(monkeypatch)
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            raise httpx.ConnectError("offline")

        async with make_router_client(handler) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer router-secret"},
                json={"model": "chat-default", "messages": []},
            )
        assert resp.status_code == 502
        assert len(calls) == 1
