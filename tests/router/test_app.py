"""Integration tests for the loopback FastAPI Model Router."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import StreamingResponse

from conftest import make_router_client, make_test_settings, set_router_env
from orchestrator.config import SettingsConfig
from router.app import _consume_sse_chunk, create_app


class TestRouterAuth:
    async def test_healthz(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Serves unauthenticated health status with endpoint and profile names."""
        set_router_env(monkeypatch)
        async with make_router_client(lambda _r: httpx.Response(200, json={})) as client:
            resp = await client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert "primary" in resp.json()["endpoints"]

    async def test_bad_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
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

    async def test_trimmed_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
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

    async def test_passthrough_routes(self, monkeypatch: pytest.MonkeyPatch) -> None:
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

    async def test_comfyui_query(self, monkeypatch: pytest.MonkeyPatch) -> None:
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

    async def test_comfyui_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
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
    async def test_invalid_json(self, monkeypatch: pytest.MonkeyPatch, raw_body: bytes) -> None:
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


class TestRouterStreamingTelemetry:
    ROUTE_LABELS = 'endpoint="primary",profile="chat-default",route="/v1/chat/completions"'
    REQ_200_LABELS = (
        'endpoint="primary",profile="chat-default",route="/v1/chat/completions",status_code="200"'
    )
    PROMPT_LABELS = 'endpoint="primary",profile="chat-default",kind="prompt"'
    COMPLETION_LABELS = 'endpoint="primary",profile="chat-default",kind="completion"'

    @staticmethod
    def _sample_lines(metrics_text: str, metric: str) -> list[str]:
        return [
            line
            for line in metrics_text.splitlines()
            if line.startswith(f"{metric}{{") or line.startswith(f"{metric} ")
        ]

    @staticmethod
    def _find_sample(metrics_text: str, metric: str, labels: str) -> str | None:
        prefix = f"{metric}{{{labels}}} "
        for line in metrics_text.splitlines():
            if line.startswith(prefix):
                return line[len(prefix) :]
        return None

    @staticmethod
    def _duration_sum(metrics_text: str) -> float:
        match = re.search(
            r"^hao_router_request_duration_seconds_sum\{[^}]*\} ([0-9.]+)$",
            metrics_text,
            re.MULTILINE,
        )
        assert match is not None, metrics_text
        return float(match.group(1))

    async def test_delayed_stream_records_duration_and_usage(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Records duration through a delayed stream and usage from its final chunk."""
        set_router_env(monkeypatch)
        first = b'data: {"id":"1","choices":[{"delta":{"content":"hi"}}]}\n\n'
        final = (
            b'data: {"id":"1","choices":[],"usage":'
            b'{"prompt_tokens":11,"completion_tokens":7}}\n\ndata: [DONE]\n\n'
        )

        class DelayedStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield first
                await asyncio.sleep(0.2)
                yield final

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                stream=DelayedStream(),
                headers={"content-type": "text/event-stream"},
            )

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={"model": "chat-default", "stream": True, "messages": []},
            )
            assert resp.status_code == 200
            assert resp.content == first + final
            metrics = await client.get("/metrics", headers=headers)
        assert metrics.status_code == 200
        assert self._duration_sum(metrics.text) >= 0.2
        assert (
            self._find_sample(
                metrics.text, "hao_router_request_duration_seconds_count", self.ROUTE_LABELS
            )
            == "1"
        )
        assert (
            self._find_sample(metrics.text, "hao_router_tokens_total", self.PROMPT_LABELS) == "11"
        )
        assert (
            self._find_sample(metrics.text, "hao_router_tokens_total", self.COMPLETION_LABELS)
            == "7"
        )
        assert (
            self._find_sample(metrics.text, "hao_router_requests_total", self.REQ_200_LABELS) == "1"
        )
        assert self._sample_lines(metrics.text, "hao_router_upstream_errors_total") == []

    async def test_split_final_usage_chunk(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Parses token usage when a single final SSE data line is split across chunks."""
        set_router_env(monkeypatch)
        part1 = b'data: {"id":"1","choices":[],"us'
        part2 = b'age":{"prompt_tokens":13,"completion_tokens":9}}\n\ndata: [DONE]\n\n'

        class SplitStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield part1
                yield part2

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                stream=SplitStream(),
                headers={"content-type": "text/event-stream"},
            )

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={"model": "chat-default", "stream": True, "messages": []},
            )
            assert resp.status_code == 200
            assert resp.content == part1 + part2
            metrics = await client.get("/metrics", headers=headers)
        assert (
            self._find_sample(metrics.text, "hao_router_tokens_total", self.PROMPT_LABELS) == "13"
        )
        assert (
            self._find_sample(metrics.text, "hao_router_tokens_total", self.COMPLETION_LABELS)
            == "9"
        )
        assert (
            self._find_sample(
                metrics.text, "hao_router_request_duration_seconds_count", self.ROUTE_LABELS
            )
            == "1"
        )
        assert (
            self._find_sample(metrics.text, "hao_router_requests_total", self.REQ_200_LABELS) == "1"
        )
        assert self._sample_lines(metrics.text, "hao_router_upstream_errors_total") == []

    async def test_trailing_usage_without_newline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Flushes and parses a final SSE data line that omits a trailing newline."""
        set_router_env(monkeypatch)
        first = b'data: {"id":"1","choices":[{"delta":{"content":"hi"}}]}\n\n'
        trailing = (
            b'data: {"id":"1","choices":[],"usage":{"prompt_tokens":5,"completion_tokens":4}}'
        )

        class TrailingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield first
                yield trailing

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                stream=TrailingStream(),
                headers={"content-type": "text/event-stream"},
            )

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={"model": "chat-default", "stream": True, "messages": []},
            )
            assert resp.status_code == 200
            assert resp.content == first + trailing
            metrics = await client.get("/metrics", headers=headers)
        assert self._find_sample(metrics.text, "hao_router_tokens_total", self.PROMPT_LABELS) == "5"
        assert (
            self._find_sample(metrics.text, "hao_router_tokens_total", self.COMPLETION_LABELS)
            == "4"
        )
        assert (
            self._find_sample(
                metrics.text, "hao_router_request_duration_seconds_count", self.ROUTE_LABELS
            )
            == "1"
        )
        assert (
            self._find_sample(metrics.text, "hao_router_requests_total", self.REQ_200_LABELS) == "1"
        )
        assert self._sample_lines(metrics.text, "hao_router_upstream_errors_total") == []

    async def test_interrupted_stream_records_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Records an upstream interruption after the first chunk with upstream_error=1."""
        set_router_env(monkeypatch)
        first = b'data: {"id":"1","choices":[{"delta":{"content":"hi"}}]}\n\n'

        class FailingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield first
                raise httpx.ReadError("stream broke")

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                stream=FailingStream(),
                headers={"content-type": "text/event-stream"},
            )

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
            with pytest.raises(httpx.ReadError):
                async with client.stream(
                    "POST",
                    "/v1/chat/completions",
                    headers=headers,
                    json={"model": "chat-default", "stream": True, "messages": []},
                ) as resp:
                    async for chunk in resp.aiter_bytes():
                        assert chunk == first
            metrics = await client.get("/metrics", headers=headers)
        assert (
            self._find_sample(metrics.text, "hao_router_requests_total", self.REQ_200_LABELS) == "1"
        )
        assert (
            self._find_sample(
                metrics.text, "hao_router_request_duration_seconds_count", self.ROUTE_LABELS
            )
            == "1"
        )
        assert (
            self._find_sample(metrics.text, "hao_router_upstream_errors_total", self.ROUTE_LABELS)
            == "1"
        )

    async def test_consumer_close_early_not_upstream_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Records early client disconnect once without blaming the upstream."""
        set_router_env(monkeypatch)
        first = b'data: {"id":"1","choices":[{"delta":{"content":"hi"}}]}\n\n'
        stream_closed = False
        first_chunk_sent = asyncio.Event()

        class InfiniteStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield first
                await asyncio.sleep(10)

            async def aclose(self) -> None:
                nonlocal stream_closed
                stream_closed = True

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                stream=InfiniteStream(),
                headers={"content-type": "text/event-stream"},
            )

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(make_test_settings(), http_client=mock_client)
        body = json.dumps({"model": "chat-default", "stream": True, "messages": []}).encode()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions",
            "query_string": b"",
            "headers": [
                (b"authorization", b"Bearer router-secret"),
                (b"content-type", b"application/json"),
            ],
        }
        sent_request = False
        seen_body: list[bytes] = []

        async def receive():
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": body, "more_body": False}
            await first_chunk_sent.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                seen_body.append(message["body"])
                first_chunk_sent.set()

        try:
            await app(scope, receive, send)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:4000",
            ) as client:
                metrics = await client.get(
                    "/metrics", headers={"Authorization": "Bearer router-secret"}
                )
        finally:
            await mock_client.aclose()

        assert seen_body == [first]
        assert stream_closed is True
        assert (
            self._find_sample(metrics.text, "hao_router_requests_total", self.REQ_200_LABELS) == "1"
        )
        assert (
            self._find_sample(
                metrics.text, "hao_router_request_duration_seconds_count", self.ROUTE_LABELS
            )
            == "1"
        )
        assert self._sample_lines(metrics.text, "hao_router_upstream_errors_total") == []

    async def test_consumer_error_not_upstream_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Does not mark downstream exceptions thrown into the stream as upstream errors."""
        set_router_env(monkeypatch)
        first = b'data: {"id":"1","choices":[{"delta":{"content":"hi"}}]}\n\n'
        stream_closed = False

        class OpenStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield first
                yield b'data: {"id":"1","choices":[{"delta":{"content":"bye"}}]}\n\n'

            async def aclose(self) -> None:
                nonlocal stream_closed
                stream_closed = True

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                stream=OpenStream(),
                headers={"content-type": "text/event-stream"},
            )

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(make_test_settings(), http_client=mock_client)
        chat_route = next(
            route for route in app.routes if getattr(route, "path", None) == "/v1/chat/completions"
        )
        body = json.dumps({"model": "chat-default", "stream": True, "messages": []}).encode()
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/chat/completions",
                "raw_path": b"/v1/chat/completions",
                "query_string": b"",
                "headers": [(b"content-type", b"application/json")],
            },
            receive=receive,
        )
        try:
            response = await chat_route.endpoint(request)
            assert isinstance(response, StreamingResponse)
            agen = response.body_iterator
            assert await agen.__anext__() == first
            with pytest.raises(RuntimeError, match="downstream boom"):
                await agen.athrow(RuntimeError("downstream boom"))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:4000",
            ) as client:
                metrics = await client.get(
                    "/metrics", headers={"Authorization": "Bearer router-secret"}
                )
        finally:
            await mock_client.aclose()

        assert stream_closed is True
        assert (
            self._find_sample(metrics.text, "hao_router_requests_total", self.REQ_200_LABELS) == "1"
        )
        assert (
            self._find_sample(
                metrics.text, "hao_router_request_duration_seconds_count", self.ROUTE_LABELS
            )
            == "1"
        )
        assert self._sample_lines(metrics.text, "hao_router_upstream_errors_total") == []

    async def test_unstarted_stream_closed_on_background(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Closes upstream stream and records once when response is never iterated."""
        set_router_env(monkeypatch)
        stream_closed = False

        class NeverStartedStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise AssertionError("stream should not be iterated")

            async def aclose(self) -> None:
                nonlocal stream_closed
                stream_closed = True

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                stream=NeverStartedStream(),
                headers={"content-type": "text/event-stream"},
            )

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(make_test_settings(), http_client=mock_client)
        chat_route = next(
            route for route in app.routes if getattr(route, "path", None) == "/v1/chat/completions"
        )
        body = json.dumps({"model": "chat-default", "stream": True, "messages": []}).encode()
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/chat/completions",
                "raw_path": b"/v1/chat/completions",
                "query_string": b"",
                "headers": [(b"content-type", b"application/json")],
            },
            receive=receive,
        )
        try:
            response = await chat_route.endpoint(request)
            assert isinstance(response, StreamingResponse)
            assert response.background is not None
            await response.background()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:4000",
            ) as client:
                metrics = await client.get(
                    "/metrics", headers={"Authorization": "Bearer router-secret"}
                )
        finally:
            await mock_client.aclose()

        assert stream_closed is True
        assert (
            self._find_sample(metrics.text, "hao_router_requests_total", self.REQ_200_LABELS) == "1"
        )
        assert (
            self._find_sample(
                metrics.text, "hao_router_request_duration_seconds_count", self.ROUTE_LABELS
            )
            == "1"
        )
        assert self._sample_lines(metrics.text, "hao_router_upstream_errors_total") == []

    def test_sse_line_buffer_is_bounded(self) -> None:
        """Drops oversized SSE lines without newline and still parses the next line."""
        buffer = bytearray()
        collected: dict[str, int] = {}
        discarding = False
        discarding = _consume_sse_chunk(
            buffer,
            b"data: " + b"x" * 40,
            collected,
            discarding=discarding,
            max_line_bytes=64,
        )
        assert len(buffer) <= 64
        discarding = _consume_sse_chunk(
            buffer,
            b"y" * 40,
            collected,
            discarding=discarding,
            max_line_bytes=64,
        )
        assert discarding is True
        assert len(buffer) == 0
        discarding = _consume_sse_chunk(
            buffer,
            b'z\ndata: {"usage":{"prompt_tokens":3,"completion_tokens":2}}\n',
            collected,
            discarding=discarding,
            max_line_bytes=64,
        )
        assert discarding is False
        assert collected == {"prompt": 3, "completion": 2}


class TestSdStudioRoutes:
    @staticmethod
    def _make_sd_settings(lora_dir: str) -> SettingsConfig:
        return SettingsConfig.model_validate(
            {
                "endpoints": {
                    "primary": {
                        "base_url": "http://127.0.0.1:8080/v1",
                        "api_key_env": "PRIMARY_API_KEY",
                    }
                },
                "profiles": {
                    "chat-default": {"endpoint": "primary", "model": "muse-glimmer-30b"},
                    "flux-img": {
                        "endpoint": "primary",
                        "model": "flux",
                        "kind": "image",
                        "lora_dir": lora_dir,
                    },
                },
            }
        )

    async def test_ui_offline(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Serves offline Image Studio HTML with security headers and no storage."""
        set_router_env(monkeypatch)
        settings = self._make_sd_settings(str(tmp_path))
        async with make_router_client(lambda _r: httpx.Response(200), settings=settings) as client:
            resp = await client.get("/sd")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
        assert "sessionStorage" not in resp.text
        assert "https://" not in resp.text and "http://" not in resp.text

    async def test_auth_and_query_rejected(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Rejects unauthenticated calls with 401 and any URL query params with 400."""
        set_router_env(monkeypatch)
        settings = self._make_sd_settings(str(tmp_path))
        headers = {"Authorization": "Bearer router-secret"}
        paths = (
            "/v1/images/models",
            "/v1/images/loras",
            "/v1/images/txt2img",
            "/v1/images/img2img",
        )
        async with make_router_client(lambda _r: httpx.Response(200), settings=settings) as client:
            for path in paths:
                assert (await client.post(path, json={})).status_code == 401
                assert (
                    await client.post(f"{path}?foo=1", headers=headers, json={})
                ).status_code == 400
                assert (await client.post(f"{path}?x", headers=headers, json={})).status_code == 400

    async def test_models_only_image(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Returns only kind=image profiles and never exposes filesystem lora_dir."""
        set_router_env(monkeypatch)
        settings = self._make_sd_settings(str(tmp_path))
        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(lambda _r: httpx.Response(200), settings=settings) as client:
            resp = await client.post("/v1/images/models", headers=headers)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert len(data) == 1
        assert data[0] == {
            "id": "flux-img",
            "endpoint": "primary",
            "model": "flux",
            "has_lora_dir": True,
        }
        assert str(tmp_path) not in resp.text

    async def test_loras_local_only(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Scans local lora_dir without waking upstream and rejects symlink tricks."""
        set_router_env(monkeypatch)
        lora_root = tmp_path / "loras"
        (lora_root / "sub").mkdir(parents=True)
        (lora_root / "alpha.safetensors").write_bytes(b"a")
        (lora_root / "sub" / "beta.gguf").write_bytes(b"b")
        (lora_root / "ignore.txt").write_text("nope", encoding="utf-8")
        (lora_root / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (lora_root / "alias.safetensors").symlink_to(lora_root / ".env")
        outside = tmp_path / "outside.safetensors"
        outside.write_bytes(b"secret")
        (lora_root / "escape.safetensors").symlink_to(outside)

        upstream_called = False

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal upstream_called
            upstream_called = True
            return httpx.Response(200)

        settings = self._make_sd_settings(str(lora_root))
        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler, settings=settings) as client:
            resp = await client.post(
                "/v1/images/loras",
                headers=headers,
                json={"model": "flux-img"},
            )
            bad = await client.post(
                "/v1/images/loras",
                headers=headers,
                json={"model": "chat-default"},
            )
        assert not upstream_called
        assert resp.status_code == 200
        assert resp.json() == {
            "model": "flux-img",
            "loras": [
                {"name": "alpha.safetensors", "path": "alpha.safetensors"},
                {"name": "sub/beta.gguf", "path": "sub/beta.gguf"},
            ],
        }
        assert bad.status_code == 404

    async def test_txt2img_and_guards(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Forwards JSON txt2img including extra sd-server fields and rejects bad LoRAs."""
        set_router_env(monkeypatch)
        lora_root = tmp_path / "loras"
        (lora_root / "sub").mkdir(parents=True)
        (lora_root / "sub" / "beta.gguf").write_bytes(b"b")
        outside = tmp_path / "outside.safetensors"
        outside.write_bytes(b"secret")
        (lora_root / "escape.safetensors").symlink_to(outside)
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"images": ["PNGDATA"]})

        settings = self._make_sd_settings(str(lora_root))
        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler, settings=settings) as client:
            ok = await client.post(
                "/v1/images/txt2img",
                headers=headers,
                json={
                    "model": "flux-img",
                    "prompt": "a cat",
                    "steps": 12,
                    "sampler_name": "euler",
                    "lora": [
                        {
                            "path": "sub/beta.gguf",
                            "multiplier": 0.8,
                            "is_high_noise": True,
                        }
                    ],
                },
            )
            bad_cases = [
                {
                    "model": "flux-img",
                    "prompt": "a cat",
                    "lora": [{"path": "../evil.safetensors", "multiplier": 1.0}],
                },
                {
                    "model": "flux-img",
                    "prompt": "a cat",
                    "lora": [{"path": "escape.safetensors", "multiplier": 1.0}],
                },
                {
                    "model": "flux-img",
                    "prompt": "a cat",
                    "lora": [{"path": "not_a_lora.txt", "multiplier": 1.0}],
                },
            ]
            for body in bad_cases:
                assert (
                    await client.post("/v1/images/txt2img", headers=headers, json=body)
                ).status_code == 400
            bad_prof = await client.post(
                "/v1/images/txt2img",
                headers=headers,
                json={"model": "chat-default", "prompt": "a cat"},
            )
        assert ok.status_code == 200 and ok.json() == {"images": ["PNGDATA"]}
        assert captured["url"] == "http://127.0.0.1:8080/upstream/flux/sdapi/v1/txt2img"
        assert captured["body"] == {
            "prompt": "a cat",
            "steps": 12,
            "sampler_name": "euler",
            "lora": [{"path": "sub/beta.gguf", "multiplier": 0.8, "is_high_noise": True}],
        }
        assert bad_prof.status_code == 404

    async def test_img2img_and_upstream_err(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Forwards img2img fields, checks init_images/mask, and returns 502 on failure."""
        set_router_env(monkeypatch)
        (tmp_path / "alpha.safetensors").write_bytes(b"a")
        captured: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"images": ["OUT"]})

        settings = self._make_sd_settings(str(tmp_path))
        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler, settings=settings) as client:
            ok = await client.post(
                "/v1/images/img2img",
                headers=headers,
                json={
                    "model": "flux-img",
                    "prompt": "relight",
                    "init_images": ["data:image/png;base64,AAA"],
                    "mask": "data:image/png;base64,BBB",
                    "denoising_strength": 0.6,
                    "lora": [{"path": "alpha.safetensors", "multiplier": 0.5}],
                },
            )
            bad_cases = [
                {"model": "flux-img", "prompt": "relight"},
                {
                    "model": "flux-img",
                    "prompt": "relight",
                    "init_images": ["data:image/png;base64,AAA"],
                    "mask": "",
                },
            ]
            for body in bad_cases:
                assert (
                    await client.post("/v1/images/img2img", headers=headers, json=body)
                ).status_code == 400
        assert ok.status_code == 200
        assert captured["url"] == "http://127.0.0.1:8080/upstream/flux/sdapi/v1/img2img"
        assert captured["body"] == {
            "prompt": "relight",
            "init_images": ["data:image/png;base64,AAA"],
            "mask": "data:image/png;base64,BBB",
            "denoising_strength": 0.6,
            "lora": [{"path": "alpha.safetensors", "multiplier": 0.5, "is_high_noise": False}],
        }

        def fail_handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

        async with make_router_client(fail_handler, settings=settings) as client:
            err = await client.post(
                "/v1/images/txt2img",
                headers=headers,
                json={"model": "flux-img", "prompt": "cat"},
            )
        assert err.status_code == 502
