"""Tests for the minimal passthrough router client."""

from __future__ import annotations

import json

import httpx
import pytest

from orchestrator.config.models import EndpointConfig
from router.client import RouterClient, filter_forward_headers


class TestFilterForwardHeaders:
    def test_strips_cookie(self) -> None:
        """Drops Cookie headers regardless of casing."""
        result = filter_forward_headers({"Cookie": "sid=abc", "cookie": "s=1", "X-Ok": "1"})
        assert result == {"X-Ok": "1"}

    def test_connection_headers(self) -> None:
        """Drops headers named in the Connection header case-insensitively."""
        result = filter_forward_headers(
            {
                "CoNnEcTiOn": "keep-alive, X-Custom-Hop , x-another",
                "x-custom-hop": "drop",
                "X-Another": "drop",
                "X-Keep": "ok",
            }
        )
        assert result == {"X-Keep": "ok"}

    def test_empty_connection(self) -> None:
        """Handles empty or whitespace-only Connection values safely."""
        result = filter_forward_headers({"Connection": " , ", "Accept": "application/json"})
        assert result == {"Accept": "application/json"}


class TestRouterClient:
    async def test_post_json(self) -> None:
        """Forwards JSON with rewritten model and Bearer token."""
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization")
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"ok": True})

        cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            upstream = RouterClient(cfg, "secret-key", client)
            resp = await upstream.post_json(
                "/v1/chat/completions",
                {"model": "chat-default", "messages": []},
                model="muse-glimmer-30b",
            )

        assert resp.status_code == 200
        assert seen["url"] == "http://127.0.0.1:8080/v1/chat/completions"
        assert seen["auth"] == "Bearer secret-key"
        assert seen["body"] == {"model": "muse-glimmer-30b", "messages": []}

    @pytest.mark.parametrize(
        ("base_url", "path", "expected"),
        [
            (
                "http://127.0.0.1:8080",
                "/v1/chat/completions",
                "http://127.0.0.1:8080/v1/chat/completions",
            ),
            (
                "http://127.0.0.1:8080/",
                "v1/chat/completions",
                "http://127.0.0.1:8080/v1/chat/completions",
            ),
            (
                "http://127.0.0.1:8080/v1",
                "/v1/chat/completions",
                "http://127.0.0.1:8080/v1/chat/completions",
            ),
            (
                "http://127.0.0.1:8080/v1",
                "v1/chat/completions",
                "http://127.0.0.1:8080/v1/chat/completions",
            ),
            (
                "http://127.0.0.1:8080/v1/",
                "v1/chat/completions",
                "http://127.0.0.1:8080/v1/chat/completions",
            ),
        ],
    )
    async def test_url_join(self, base_url: str, path: str, expected: str) -> None:
        """Preserves /v1 on root base_url and avoids doubling /v1 on relative paths."""
        seen_url = ""

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal seen_url
            seen_url = str(request.url)
            return httpx.Response(200, json={"ok": True})

        cfg = EndpointConfig(base_url=base_url)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            upstream = RouterClient(cfg, None, client)
            resp = await upstream.post_json(path, {"messages": []})

        assert resp.status_code == 200
        assert seen_url == expected

    async def test_stream_json(self) -> None:
        """Streams raw SSE bytes and closes the upstream response."""
        sse = b'data: {"id":"1"}\n\ndata: [DONE]\n\n'

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["stream"] is True
            assert body["model"] == "muse-glimmer-30b"
            return httpx.Response(
                200,
                content=sse,
                headers={"content-type": "text/event-stream"},
            )

        cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            upstream = RouterClient(cfg, "secret-key", client)
            stream = await upstream.stream_json(
                "/v1/chat/completions",
                {"messages": []},
                model="muse-glimmer-30b",
            )
            data = b"".join([chunk async for chunk in stream.chunks])

        assert stream.status_code == 200
        assert data == sse

    async def test_stream_json_aclose_unstarted(self) -> None:
        """Closes the underlying upstream response even if chunks is never iterated."""
        closed = False

        class UnstartedStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise AssertionError("stream should not be iterated")

            async def aclose(self) -> None:
                nonlocal closed
                closed = True

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                stream=UnstartedStream(),
                headers={"content-type": "text/event-stream"},
            )

        cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            upstream = RouterClient(cfg, "secret-key", client)
            stream = await upstream.stream_json(
                "/v1/chat/completions",
                {"messages": []},
                model="muse-glimmer-30b",
            )
            await stream.aclose()
            await stream.aclose()

        assert closed is True

    async def test_post_multipart(self) -> None:
        """Forwards multipart form data and file upload with rewritten model."""
        seen_url = ""

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal seen_url
            seen_url = str(request.url)
            assert b"faster-whisper-large-v3-turbo" in request.content
            assert b"clip.wav" in request.content
            return httpx.Response(200, json={"text": "hi"})

        cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            upstream = RouterClient(cfg, None, client)
            resp = await upstream.post_multipart(
                "/v1/audio/transcriptions",
                {"language": "en"},
                ("clip.wav", b"123", "audio/wav"),
                model="faster-whisper-large-v3-turbo",
            )

        assert resp.status_code == 200
        assert seen_url == "http://127.0.0.1:8080/v1/audio/transcriptions"

    async def test_passthrough_root(self) -> None:
        """Strips trailing /v1, preserves query/headers, and replaces caller auth."""
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = request.headers
            return httpx.Response(200, content=b'{"devices":[]}')

        cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            upstream = RouterClient(cfg, "upstream-key", client)
            resp = await upstream.passthrough(
                "GET",
                "/upstream/comfyui/system_stats",
                "verbose=1",
                {
                    "Authorization": "Bearer caller-key",
                    "Connection": "X-Hop-Secret",
                    "Cookie": "session=caller",
                    "Host": "127.0.0.1:4000",
                    "X-Hop-Secret": "leak",
                    "X-Test": "yes",
                },
                b"",
            )

        assert resp.status_code == 200
        assert captured["url"] == "http://127.0.0.1:8080/upstream/comfyui/system_stats?verbose=1"
        headers = captured["headers"]
        assert isinstance(headers, httpx.Headers)
        assert headers["authorization"] == "Bearer upstream-key"
        assert headers["x-test"] == "yes"
        assert "cookie" not in headers
        assert "x-hop-secret" not in headers

    async def test_post_root_json(self) -> None:
        """Strips /v1 for root-mounted JSON POST and forwards upstream Bearer auth."""
        seen: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization")
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"images": ["abc"]})

        cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            upstream = RouterClient(cfg, "upstream-key", client)
            resp = await upstream.post_root_json(
                "/upstream/flux/sdapi/v1/txt2img",
                {"prompt": "cat", "steps": 20},
            )

        assert resp.status_code == 200
        assert seen["url"] == "http://127.0.0.1:8080/upstream/flux/sdapi/v1/txt2img"
        assert seen["auth"] == "Bearer upstream-key"
        assert seen["body"] == {"prompt": "cat", "steps": 20}

    async def test_transport_error(self) -> None:
        """Lets httpx.HTTPError propagate when the endpoint cannot be reached."""

        def handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("unreachable")

        cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            upstream = RouterClient(cfg, None, client)
            with pytest.raises(httpx.ConnectError):
                await upstream.post_json("/v1/chat/completions", {"messages": []})
