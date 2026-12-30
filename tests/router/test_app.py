"""Integration tests for the loopback FastAPI Model Router."""

from __future__ import annotations

import json

import httpx
import pytest

from conftest import make_router_client, make_test_settings, set_router_env
from router.app import create_app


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

    async def test_whitespace_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns 503 when ROUTER_API_KEY contains only whitespace."""
        set_router_env(monkeypatch, router_key="   \t\n  ")
        async with make_router_client(lambda _r: httpx.Response(200, json={})) as client:
            resp = await client.get("/v1/models", headers={"Authorization": "Bearer anything"})
        assert resp.status_code == 503

    async def test_non_ascii_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Rejects non-ASCII Bearer tokens with 401 instead of raising TypeError."""
        set_router_env(monkeypatch)
        async with make_router_client(lambda _r: httpx.Response(200, json={})) as client:
            resp = await client.get(
                "/v1/models",
                headers=[(b"authorization", "Bearer café".encode("latin-1"))],
            )
        assert resp.status_code == 401

    async def test_key_whitespace_trimmed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Strips leading and trailing whitespace from configured ROUTER_API_KEY."""
        set_router_env(monkeypatch, router_key="  router-secret\n")
        async with make_router_client(lambda _r: httpx.Response(200, json={})) as client:
            resp = await client.get("/v1/models", headers={"Authorization": "Bearer router-secret"})
        assert resp.status_code == 200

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

    @pytest.mark.parametrize(
        "raw_path",
        [
            "/upstream/comfyui/%2e%2e/%2e%2e/v1/models",
            "/upstream/comfyui/sub/%2e%2e/%2e%2e/secret",
            "/upstream/comfyui/..%5c..%5cetc/passwd",
            "/upstream/comfyui/foo%5cbar",
            "/upstream/comfyui/system_stats%3fadmin=1",
            "/upstream/comfyui/system_stats%23fragment",
            "/upstream/comfyui/bad%00path",
            "/upstream/comfyui/bad%09path",
            "/upstream/comfyui/bad%1fpath",
        ],
    )
    async def test_comfyui_bad_path(self, monkeypatch: pytest.MonkeyPatch, raw_path: str) -> None:
        """Rejects traversal, backslash, query, fragment, and control chars with 400."""
        set_router_env(monkeypatch)
        upstream_called = False

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal upstream_called
            upstream_called = True
            return httpx.Response(200, json={})

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
            resp = await client.get(raw_path, headers=headers)
        assert resp.status_code == 400
        assert not upstream_called

    async def test_comfyui_valid_path_and_query(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Allows valid nested ComfyUI paths and forwards real query parameters."""
        set_router_env(monkeypatch)
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            return httpx.Response(200, json={"ok": True})

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
            resp = await client.get(
                "/upstream/comfyui/view/item..v2.png?filename=a.png",
                headers=headers,
            )
        assert resp.status_code == 200
        assert seen_urls == [
            "http://127.0.0.1:8080/upstream/comfyui/view/item..v2.png?filename=a.png"
        ]

    async def test_comfyui_prefix_escape_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Rejects normalized paths escaping the configured prefix."""
        set_router_env(monkeypatch)
        monkeypatch.setattr(
            "router.app.posixpath.normpath",
            lambda _path: "/upstream/comfyui2/system_stats",
        )
        upstream_called = False

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal upstream_called
            upstream_called = True
            return httpx.Response(200, json={})

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
            resp = await client.get("/upstream/comfyui/system_stats", headers=headers)
        assert resp.status_code == 400
        assert not upstream_called

    @pytest.mark.parametrize(
        "raw_body",
        [b"", b"{bad json", b"\xff\xfe"],
        ids=["empty", "malformed", "non_utf8"],
    )
    async def test_invalid_json_body(
        self, monkeypatch: pytest.MonkeyPatch, raw_body: bytes
    ) -> None:
        """Returns 400 for empty, malformed, or non-UTF-8 JSON request bodies."""
        set_router_env(monkeypatch)
        upstream_called = False

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal upstream_called
            upstream_called = True
            return httpx.Response(200, json={})

        headers = {
            "Authorization": "Bearer router-secret",
            "Content-Type": "application/json",
        }
        async with make_router_client(handler) as client:
            resp = await client.post("/v1/chat/completions", headers=headers, content=raw_body)
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid JSON request body"
        assert not upstream_called


class TestRouterLifespan:
    async def test_repeated_lifespan_recreates_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Creates and closes a fresh owned AsyncClient on each lifespan cycle."""
        set_router_env(monkeypatch)
        real_async_client = httpx.AsyncClient
        created: list[httpx.AsyncClient] = []

        def fake_async_client(*, timeout: float = 600.0) -> httpx.AsyncClient:
            client = real_async_client(
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
                timeout=timeout,
            )
            created.append(client)
            return client

        monkeypatch.setattr("router.app.httpx.AsyncClient", fake_async_client)
        app = create_app(make_test_settings())
        assert created == []

        headers = {"Authorization": "Bearer router-secret"}
        for cycle in range(2):
            async with app.router.lifespan_context(app):
                assert len(created) == cycle + 1
                assert not created[-1].is_closed
                async with real_async_client(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1:4000",
                ) as api_client:
                    resp = await api_client.post(
                        "/v1/chat/completions",
                        headers=headers,
                        json={"model": "chat-default", "messages": []},
                    )
                assert resp.status_code == 200
            assert created[-1].is_closed

        assert created[0] is not created[1]
