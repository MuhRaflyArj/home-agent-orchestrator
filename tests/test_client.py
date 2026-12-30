"""Unit tests for the unified provider-agnostic OpenAI-compatible client."""

from __future__ import annotations

import json

import httpx
import pytest

from orchestrator.config.models import EndpointConfig
from router.client import OpenAICompatClient, UpstreamError


async def test_chat_usage_and_streaming() -> None:
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        body = json.loads(request.content)
        assert body["model"] == "muse-glimmer-30b"
        if body.get("stream"):
            sse = (
                'data: {"id":"1","choices":[{"delta":{"content":"hi"}}]}\n\n'
                'data: {"id":"1","choices":[],"usage":{"prompt_tokens":10,'
                '"completion_tokens":5,"total_tokens":15,"cost":0.002}}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                content=sse.encode(),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                "id": "1",
                "choices": [{"message": {"role": "assistant", "content": "hello"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            },
        )

    cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        upstream = OpenAICompatClient("primary", cfg, "primary-secret", client)
        resp = await upstream.chat_completions(
            {"model": "chat-default", "messages": [{"role": "user", "content": "hi"}]},
            "muse-glimmer-30b",
        )
        assert resp.status_code == 200
        assert resp.usage.total_tokens == 6

        stream = await upstream.stream_chat_completions(
            {"model": "chat-default", "messages": [{"role": "user", "content": "hi"}]},
            "muse-glimmer-30b",
        )
        chunks = [c async for c in stream.chunks]
        assert b"hi" in b"".join(chunks)
        assert stream.usage.prompt_tokens == 10
        assert stream.usage.completion_tokens == 5
        assert stream.usage.cost_usd == pytest.approx(0.002)

    assert seen_auth == ["Bearer primary-secret", "Bearer primary-secret"]


async def test_passthrough_endpoints_and_comfyui_strips_v1() -> None:
    captured_urls: list[str] = []
    captured_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        captured_headers.append(request.headers)
        if request.url.path.endswith("/audio/speech"):
            return httpx.Response(200, content=b"WAV", headers={"content-type": "audio/wav"})
        return httpx.Response(200, json={"ok": True})

    cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        upstream = OpenAICompatClient("primary", cfg, "upstream-key", client)
        assert (await upstream.embeddings({"input": "hi"}, "emb")).status_code == 200
        assert (
            await upstream.passthrough_json("/v1/rerank", {"query": "q", "documents": ["a"]}, "rr")
        ).status_code == 200
        assert (
            await upstream.passthrough_json("/v1/systemone", {"questions": []}, "ev")
        ).status_code == 200
        tts = await upstream.audio_speech({"input": "hi"}, "tts")
        assert tts.status_code == 200 and tts.content == b"WAV"
        assert (
            await upstream.audio_transcriptions({}, ("a.wav", b"123", "audio/wav"), "stt")
        ).status_code == 200
        assert (await upstream.images_generations({"prompt": "cat"}, "flux")).status_code == 200
        assert (
            await upstream.comfyui_passthrough(
                "GET",
                "/upstream/comfyui",
                "system_stats",
                "verbose=1",
                {"Authorization": "Bearer caller-key", "Host": "127.0.0.1:4000", "X-Test": "yes"},
                b"",
            )
        ).status_code == 200

    assert captured_urls[-1] == "http://127.0.0.1:8080/upstream/comfyui/system_stats?verbose=1"
    assert captured_headers[-1]["authorization"] == "Bearer upstream-key"
    assert captured_headers[-1]["x-test"] == "yes"


async def test_transport_error_raises_upstream_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("endpoint unreachable")

    cfg = EndpointConfig(base_url="http://127.0.0.1:8080/v1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        upstream = OpenAICompatClient("primary", cfg, None, client)
        with pytest.raises(UpstreamError) as exc_info:
            await upstream.chat_completions(
                {"messages": [{"role": "user", "content": "hi"}]},
                "muse-glimmer-30b",
            )
    assert exc_info.value.status_code == 502
