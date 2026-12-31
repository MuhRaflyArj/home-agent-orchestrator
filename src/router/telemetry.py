"""Dependency-free Prometheus metrics registry and optional Langfuse trace emitter."""

from __future__ import annotations

import base64
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{_escape_label(v)}"' for k, v in labels)
    return f"{{{inner}}}"


def extract_token_usage(raw_body: bytes) -> dict[str, int]:
    """Extract non-secret token counts from an OpenAI-compatible JSON response."""
    try:
        data = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return {}

    counts: dict[str, int] = {}
    prompt = usage.get("prompt_tokens")
    if isinstance(prompt, int) and not isinstance(prompt, bool) and prompt >= 0:
        counts["prompt"] = prompt
    completion = usage.get("completion_tokens")
    if isinstance(completion, int) and not isinstance(completion, bool) and completion >= 0:
        counts["completion"] = completion

    cached = usage.get("cached_tokens")
    if cached is None and isinstance(usage.get("prompt_tokens_details"), dict):
        cached = usage["prompt_tokens_details"].get("cached_tokens")
    if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0:
        counts["cached"] = cached
    return counts


class RouterMetrics:
    """In-memory Prometheus exposition registry for the loopback Model Router."""

    def __init__(self) -> None:
        self._requests: dict[tuple[str, str, str, str], int] = {}
        self._duration_sum: dict[tuple[str, str, str], float] = {}
        self._duration_count: dict[tuple[str, str, str], int] = {}
        self._upstream_errors: dict[tuple[str, str, str], int] = {}
        self._tokens: dict[tuple[str, str, str], int] = {}

    def record(
        self,
        *,
        endpoint: str,
        profile: str,
        route: str,
        status_code: int,
        duration_sec: float,
        usage: dict[str, int] | None = None,
        upstream_error: bool = False,
    ) -> None:
        """Record one completed or failed routed request."""
        req_key = (endpoint, profile, route, str(status_code))
        self._requests[req_key] = self._requests.get(req_key, 0) + 1

        lat_key = (endpoint, profile, route)
        self._duration_sum[lat_key] = self._duration_sum.get(lat_key, 0.0) + max(0.0, duration_sec)
        self._duration_count[lat_key] = self._duration_count.get(lat_key, 0) + 1

        if upstream_error:
            self._upstream_errors[lat_key] = self._upstream_errors.get(lat_key, 0) + 1

        if usage:
            for kind, value in usage.items():
                tok_key = (endpoint, profile, kind)
                self._tokens[tok_key] = self._tokens.get(tok_key, 0) + value

    def render_prometheus(self) -> str:
        """Render current counters in Prometheus 0.0.4 text exposition format."""
        lines = [
            "# HELP hao_router_up Loopback Model Router availability gauge.",
            "# TYPE hao_router_up gauge",
            "hao_router_up 1",
            "# HELP hao_router_requests_total Total routed requests.",
            "# TYPE hao_router_requests_total counter",
        ]
        for (endpoint, profile, route, status_code), count in sorted(self._requests.items()):
            lbl = _format_labels(
                (
                    ("endpoint", endpoint),
                    ("profile", profile),
                    ("route", route),
                    ("status_code", status_code),
                )
            )
            lines.append(f"hao_router_requests_total{lbl} {count}")

        lines.extend(
            [
                "# HELP hao_router_request_duration_seconds Routed request latency totals.",
                "# TYPE hao_router_request_duration_seconds summary",
            ]
        )
        for (endpoint, profile, route), total in sorted(self._duration_sum.items()):
            lbl = _format_labels(
                (
                    ("endpoint", endpoint),
                    ("profile", profile),
                    ("route", route),
                )
            )
            lines.append(f"hao_router_request_duration_seconds_sum{lbl} {total:.6f}")
            lines.append(
                f"hao_router_request_duration_seconds_count{lbl} "
                f"{self._duration_count[(endpoint, profile, route)]}"
            )

        lines.extend(
            [
                "# HELP hao_router_upstream_errors_total Upstream HTTP transport errors.",
                "# TYPE hao_router_upstream_errors_total counter",
            ]
        )
        for (endpoint, profile, route), count in sorted(self._upstream_errors.items()):
            lbl = _format_labels(
                (
                    ("endpoint", endpoint),
                    ("profile", profile),
                    ("route", route),
                )
            )
            lines.append(f"hao_router_upstream_errors_total{lbl} {count}")

        lines.extend(
            [
                "# HELP hao_router_tokens_total Reported token usage per endpoint and profile.",
                "# TYPE hao_router_tokens_total counter",
            ]
        )
        for (endpoint, profile, kind), count in sorted(self._tokens.items()):
            lbl = _format_labels(
                (
                    ("endpoint", endpoint),
                    ("profile", profile),
                    ("kind", kind),
                )
            )
            lines.append(f"hao_router_tokens_total{lbl} {count}")

        return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class LangfuseConfig:
    """Optional Langfuse HTTP ingestion configuration."""

    base_url: str
    public_key: str
    secret_key: str
    log_content: bool = False


class LangfuseEmitter:
    """Best-effort Langfuse ingestion client wired once into the Model Router."""

    def __init__(
        self,
        config: LangfuseConfig | None,
        http_client: httpx.AsyncClient,
    ) -> None:
        self.config = config
        self._client = http_client

    @property
    def enabled(self) -> bool:
        """Return True when Langfuse URL and API keys are configured."""
        return self.config is not None

    @classmethod
    def from_env(cls, http_client: httpx.AsyncClient) -> LangfuseEmitter:
        """Construct an emitter from LANGFUSE_* environment variables."""
        base_url = os.environ.get("LANGFUSE_BASE_URL", "").strip().rstrip("/")
        public_key = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
        secret_key = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
        if not base_url or not public_key or not secret_key:
            return cls(None, http_client)
        if not (base_url.startswith("http://") or base_url.startswith("https://")):
            logger.warning("Ignoring invalid LANGFUSE_BASE_URL (must be http/https)")
            return cls(None, http_client)
        log_content = os.environ.get("LANGFUSE_LOG_CONTENT", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        return cls(
            LangfuseConfig(
                base_url=base_url,
                public_key=public_key,
                secret_key=secret_key,
                log_content=log_content,
            ),
            http_client,
        )

    async def emit_generation(
        self,
        *,
        endpoint: str,
        profile: str,
        route: str,
        model: str,
        status_code: int,
        duration_sec: float,
        usage: dict[str, int] | None = None,
        error: str | None = None,
        request_payload: dict[str, Any] | None = None,
    ) -> None:
        """Emit a single trace + generation event without failing caller requests."""
        cfg = self.config
        if cfg is None:
            return

        now_iso = datetime.now(UTC).isoformat()
        trace_id = str(uuid.uuid4())
        gen_id = str(uuid.uuid4())
        auth_bytes = f"{cfg.public_key}:{cfg.secret_key}".encode()
        auth_header = "Basic " + base64.b64encode(auth_bytes).decode("ascii")

        usage_body: dict[str, int] = {}
        if usage:
            if "prompt" in usage:
                usage_body["input"] = usage["prompt"]
            if "completion" in usage:
                usage_body["output"] = usage["completion"]

        gen_body: dict[str, Any] = {
            "id": gen_id,
            "traceId": trace_id,
            "name": f"{route}:{profile}",
            "model": model,
            "startTime": now_iso,
            "endTime": now_iso,
            "level": "ERROR" if status_code >= 400 else "DEFAULT",
            "metadata": {
                "endpoint": endpoint,
                "profile": profile,
                "route": route,
                "status_code": status_code,
                "duration_ms": round(max(0.0, duration_sec) * 1000.0, 2),
            },
        }
        if error:
            gen_body["statusMessage"] = error
        if usage_body:
            gen_body["usage"] = usage_body
        if cfg.log_content and request_payload is not None:
            gen_body["input"] = request_payload

        batch = {
            "batch": [
                {
                    "id": str(uuid.uuid4()),
                    "type": "trace-create",
                    "timestamp": now_iso,
                    "body": {
                        "id": trace_id,
                        "name": f"hao-router:{route}",
                        "timestamp": now_iso,
                        "metadata": {"endpoint": endpoint, "profile": profile},
                    },
                },
                {
                    "id": str(uuid.uuid4()),
                    "type": "generation-create",
                    "timestamp": now_iso,
                    "body": gen_body,
                },
            ]
        }
        try:
            await self._client.post(
                f"{cfg.base_url}/api/public/ingestion",
                json=batch,
                headers={"Authorization": auth_header},
                timeout=3.0,
            )
        except httpx.HTTPError as exc:
            logger.debug("Langfuse trace emission failed: %s", exc)
