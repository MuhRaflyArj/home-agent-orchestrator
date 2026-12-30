"""Single provider-agnostic OpenAI-compatible HTTP/SSE passthrough client."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from orchestrator.config.models import EndpointConfig


class UpstreamError(RuntimeError):
    """Raised when an upstream endpoint call fails with a transport or protocol error."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"Upstream error ({status_code}): {detail}")


@dataclass(slots=True)
class UsageMetrics:
    """Normalized token and cost accounting parsed from OpenAI-compatible payloads."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float | None = None

    def merge(self, other: UsageMetrics) -> None:
        """Update non-zero token/cost fields from another usage snapshot."""
        if other.prompt_tokens:
            self.prompt_tokens = other.prompt_tokens
        if other.completion_tokens:
            self.completion_tokens = other.completion_tokens
        if other.total_tokens:
            self.total_tokens = other.total_tokens
        elif self.prompt_tokens or self.completion_tokens:
            self.total_tokens = self.prompt_tokens + self.completion_tokens
        if other.cost_usd is not None:
            self.cost_usd = other.cost_usd


@dataclass(slots=True)
class ProxyResponse:
    """Normalized HTTP response returned by ``OpenAICompatClient``."""

    status_code: int
    content: bytes
    media_type: str = "application/json"
    usage: UsageMetrics = field(default_factory=UsageMetrics)


@dataclass(slots=True)
class StreamResult:
    """Streaming SSE chunk iterator paired with mutable usage populated at stream end."""

    chunks: AsyncIterator[bytes]
    usage: UsageMetrics = field(default_factory=UsageMetrics)
    status_code: int = 200
    media_type: str = "text/event-stream"


_HOP_BY_HOP_HEADERS = frozenset(
    {
        "authorization",
        "connection",
        "content-length",
        "host",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


def filter_forward_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Strip hop-by-hop, Authorization, and Host headers before forwarding upstream."""
    return {k: v for k, v in headers.items() if k.lower() not in _HOP_BY_HOP_HEADERS}


def extract_openai_usage(payload: Mapping[str, Any]) -> UsageMetrics:
    """Extract normalized usage (plus optional upstream ``cost``) from an OpenAI payload."""
    usage_raw = payload.get("usage")
    if not isinstance(usage_raw, Mapping):
        return UsageMetrics()
    prompt_tokens = int(usage_raw.get("prompt_tokens") or 0)
    completion_tokens = int(usage_raw.get("completion_tokens") or 0)
    total_tokens = int(usage_raw.get("total_tokens") or (prompt_tokens + completion_tokens))
    raw_cost = usage_raw.get("cost")
    cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else None
    return UsageMetrics(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_usd=cost_usd,
    )


def _join_root_url(base_url: str, path: str) -> str:
    """Join ``path`` onto the endpoint root URL, stripping a trailing ``/v1``."""
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return f"{root}/{path.lstrip('/')}"


def _extract_response_usage(content: bytes, media_type: str) -> UsageMetrics:
    if "json" not in media_type.lower():
        return UsageMetrics()
    try:
        parsed = json.loads(content)
    except ValueError:
        return UsageMetrics()
    if isinstance(parsed, Mapping):
        return extract_openai_usage(parsed)
    return UsageMetrics()


class OpenAICompatClient:
    """Unified passthrough client for any OpenAI-compatible inference endpoint."""

    def __init__(
        self,
        name: str,
        config: EndpointConfig,
        api_key: str | None,
        client: httpx.AsyncClient,
    ) -> None:
        self.name = name
        self.config = config
        self.api_key = api_key
        self.client = client

    def _auth_headers(self) -> dict[str, str]:
        if self.api_key:
            return {"Authorization": f"Bearer {self.api_key}"}
        return {}

    async def _post_json(self, url: str, body: dict[str, Any]) -> ProxyResponse:
        try:
            resp = await self.client.post(url, json=body, headers=self._auth_headers())
        except httpx.HTTPError as exc:
            raise UpstreamError(502, str(exc)) from exc
        media_type = resp.headers.get("content-type", "application/json")
        return ProxyResponse(
            status_code=resp.status_code,
            content=resp.content,
            media_type=media_type,
            usage=_extract_response_usage(resp.content, media_type),
        )

    async def chat_completions(
        self,
        payload: dict[str, Any],
        model: str,
    ) -> ProxyResponse:
        """Execute a non-streaming ``/chat/completions`` request."""
        body = {**payload, "model": model, "stream": False}
        return await self._post_json(f"{self.config.base_url}/chat/completions", body)

    async def stream_chat_completions(
        self,
        payload: dict[str, Any],
        model: str,
    ) -> StreamResult:
        """Execute a streaming ``/chat/completions`` request yielding raw SSE bytes."""
        body = {**payload, "model": model, "stream": True}
        usage = UsageMetrics()
        req = self.client.build_request(
            "POST",
            f"{self.config.base_url}/chat/completions",
            json=body,
            headers=self._auth_headers(),
        )
        try:
            resp = await self.client.send(req, stream=True)
        except httpx.HTTPError as exc:
            raise UpstreamError(502, str(exc)) from exc

        media_type = resp.headers.get("content-type", "text/event-stream")

        async def _iter() -> AsyncIterator[bytes]:
            line_buf = b""
            try:
                async for chunk in resp.aiter_bytes():
                    line_buf += chunk
                    while b"\n" in line_buf:
                        raw_line, line_buf = line_buf.split(b"\n", 1)
                        self._capture_sse_usage(raw_line, usage)
                    yield chunk
                if line_buf:
                    self._capture_sse_usage(line_buf, usage)
            finally:
                await resp.aclose()

        return StreamResult(
            chunks=_iter(),
            usage=usage,
            status_code=resp.status_code,
            media_type=media_type,
        )

    @staticmethod
    def _capture_sse_usage(raw_line: bytes, usage: UsageMetrics) -> None:
        line = raw_line.strip()
        if not line.startswith(b"data:"):
            return
        data = line[5:].strip()
        if not data or data == b"[DONE]":
            return
        try:
            parsed = json.loads(data)
        except ValueError:
            return
        if isinstance(parsed, Mapping):
            usage.merge(extract_openai_usage(parsed))

    async def embeddings(
        self,
        payload: dict[str, Any],
        model: str,
    ) -> ProxyResponse:
        """Execute an ``/embeddings`` request."""
        body = {**payload, "model": model}
        return await self._post_json(f"{self.config.base_url}/embeddings", body)

    async def passthrough_json(
        self,
        path: str,
        payload: dict[str, Any],
        model: str | None = None,
    ) -> ProxyResponse:
        """Forward a JSON POST request (e.g. ``/v1/rerank``, ``/v1/systemone``)."""
        body = dict(payload)
        if model is not None:
            body["model"] = model
        url = f"{self.config.base_url}/{path.removeprefix('/v1/').lstrip('/')}"
        return await self._post_json(url, body)

    async def audio_speech(
        self,
        payload: dict[str, Any],
        model: str,
    ) -> ProxyResponse:
        """Execute a TTS ``/audio/speech`` request."""
        body = {**payload, "model": model}
        return await self._post_json(f"{self.config.base_url}/audio/speech", body)

    async def audio_transcriptions(
        self,
        form_data: dict[str, str],
        file_field: tuple[str, bytes, str],
        model: str,
    ) -> ProxyResponse:
        """Execute a multipart STT ``/audio/transcriptions`` request."""
        data = {**form_data, "model": model}
        try:
            resp = await self.client.post(
                f"{self.config.base_url}/audio/transcriptions",
                data=data,
                files={"file": file_field},
                headers=self._auth_headers(),
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(502, str(exc)) from exc
        media_type = resp.headers.get("content-type", "application/json")
        return ProxyResponse(
            status_code=resp.status_code,
            content=resp.content,
            media_type=media_type,
        )

    async def images_generations(
        self,
        payload: dict[str, Any],
        model: str,
    ) -> ProxyResponse:
        """Execute an ``/images/generations`` request."""
        body = {**payload, "model": model}
        return await self._post_json(f"{self.config.base_url}/images/generations", body)

    async def comfyui_passthrough(
        self,
        method: str,
        endpoint_prefix: str,
        subpath: str,
        query: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> ProxyResponse:
        """Proxy an arbitrary HTTP request to an upstream ComfyUI endpoint."""
        # llama-swap mounts ComfyUI at root /upstream/comfyui/..., not under /v1.
        joined = (
            f"{endpoint_prefix.rstrip('/')}/{subpath.lstrip('/')}" if subpath else endpoint_prefix
        )
        url = _join_root_url(self.config.base_url, joined)
        if query:
            url = f"{url}?{query}"
        out_headers = filter_forward_headers(headers)
        out_headers.update(self._auth_headers())
        try:
            resp = await self.client.request(
                method,
                url,
                headers=out_headers,
                content=body or None,
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(502, str(exc)) from exc
        media_type = resp.headers.get("content-type", "application/octet-stream")
        return ProxyResponse(
            status_code=resp.status_code,
            content=resp.content,
            media_type=media_type,
        )
