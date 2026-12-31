"""Minimal HTTP/SSE passthrough client for OpenAI-compatible APIs."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from orchestrator.config.models import EndpointConfig

SKIP_HEADERS = frozenset(
    {
        "authorization",
        "connection",
        "content-length",
        "cookie",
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


@dataclass(slots=True)
class ProxyResponse:
    """HTTP response returned by RouterClient."""

    status_code: int
    content: bytes
    media_type: str = "application/json"


@dataclass(slots=True)
class StreamResult:
    """Streaming SSE byte iterator and response metadata."""

    chunks: AsyncIterator[bytes]
    status_code: int = 200
    media_type: str = "text/event-stream"
    _close: Callable[[], Awaitable[None]] | None = None

    async def aclose(self) -> None:
        """Close the underlying upstream response even if iteration never started."""
        if self._close is not None:
            await self._close()
        elif isinstance(self.chunks, AsyncGenerator):
            await self.chunks.aclose()


def filter_forward_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Strip hop-by-hop, Cookie, Authorization, and Host headers before forwarding."""
    skip = set(SKIP_HEADERS)
    for k, v in headers.items():
        if k.lower() == "connection":
            skip.update(name.strip().lower() for name in v.split(",") if name.strip())
    return {k: v for k, v in headers.items() if k.lower() not in skip}


def _join_root_url(base_url: str, path: str) -> str:
    """Join path onto the endpoint root URL, stripping a trailing /v1."""
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    return f"{root}/{path.lstrip('/')}"


class RouterClient:
    """Passthrough client for any OpenAI-compatible API endpoint."""

    def __init__(
        self,
        config: EndpointConfig,
        api_key: str | None,
        client: httpx.AsyncClient,
    ) -> None:
        self.config = config
        self.api_key = api_key
        self.client = client

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def _url(self, path: str) -> str:
        rel = path.lstrip("/")
        if urlsplit(self.config.base_url).path.strip("/"):
            rel = rel.removeprefix("v1/")
        return f"{self.config.base_url.rstrip('/')}/{rel}"

    async def post_json(
        self,
        path: str,
        payload: dict[str, Any],
        model: str | None = None,
    ) -> ProxyResponse:
        """Forward a JSON POST request with an optional model rewrite."""
        body = {**payload, "model": model} if model is not None else dict(payload)
        resp = await self.client.post(self._url(path), json=body, headers=self._auth_headers())
        return ProxyResponse(
            status_code=resp.status_code,
            content=resp.content,
            media_type=resp.headers.get("content-type", "application/json"),
        )

    async def post_root_json(
        self,
        path: str,
        payload: dict[str, Any],
    ) -> ProxyResponse:
        """Forward a JSON POST request to a root-mounted path (strips trailing /v1)."""
        resp = await self.client.post(
            _join_root_url(self.config.base_url, path),
            json=payload,
            headers=self._auth_headers(),
        )
        return ProxyResponse(
            status_code=resp.status_code,
            content=resp.content,
            media_type=resp.headers.get("content-type", "application/json"),
        )

    async def stream_json(
        self,
        path: str,
        payload: dict[str, Any],
        model: str | None = None,
    ) -> StreamResult:
        """Forward a streaming JSON POST request yielding raw SSE bytes."""
        body = {**payload, "stream": True}
        if model is not None:
            body["model"] = model
        req = self.client.build_request(
            "POST",
            self._url(path),
            json=body,
            headers=self._auth_headers(),
        )
        resp = await self.client.send(req, stream=True)

        closed = False

        async def _close() -> None:
            nonlocal closed
            if not closed:
                await resp.aclose()
                closed = True

        async def _iter() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
            finally:
                await _close()

        return StreamResult(
            chunks=_iter(),
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "text/event-stream"),
            _close=_close,
        )

    async def post_multipart(
        self,
        path: str,
        form_data: dict[str, str],
        file_field: tuple[str, bytes, str],
        model: str | None = None,
    ) -> ProxyResponse:
        """Forward a multipart POST request with an optional model rewrite."""
        data = {**form_data, "model": model} if model is not None else dict(form_data)
        resp = await self.client.post(
            self._url(path),
            data=data,
            files={"file": file_field},
            headers=self._auth_headers(),
        )
        return ProxyResponse(
            status_code=resp.status_code,
            content=resp.content,
            media_type=resp.headers.get("content-type", "application/json"),
        )

    async def passthrough(
        self,
        method: str,
        path: str,
        query: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> ProxyResponse:
        """Proxy an arbitrary HTTP request to a root-mounted path (strips trailing /v1)."""
        url = _join_root_url(self.config.base_url, path)
        if query:
            url = f"{url}?{query}"
        out_headers = filter_forward_headers(headers)
        out_headers.update(self._auth_headers())
        resp = await self.client.request(method, url, headers=out_headers, content=body or None)
        return ProxyResponse(
            status_code=resp.status_code,
            content=resp.content,
            media_type=resp.headers.get("content-type", "application/octet-stream"),
        )
