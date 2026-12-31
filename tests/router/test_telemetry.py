"""Tests for router Prometheus metrics, optional Langfuse emitter, and Layer 1 contract."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from conftest import REPO_ROOT, make_router_client, set_router_env
from router.telemetry import (
    LangfuseConfig,
    LangfuseEmitter,
    RouterMetrics,
    extract_token_usage,
)


class TestRouterMetrics:
    def test_extract_token_usage(self) -> None:
        """Extracts prompt, completion, and cached token counts from OpenAI JSON payloads."""
        raw = json.dumps(
            {
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 45,
                    "prompt_tokens_details": {"cached_tokens": 80},
                }
            }
        ).encode()
        assert extract_token_usage(raw) == {"prompt": 120, "completion": 45, "cached": 80}
        assert extract_token_usage(b"not-json") == {}
        assert extract_token_usage(b'{"usage": {"prompt_tokens": true}}') == {}

    def test_render_prometheus(self) -> None:
        """Renders escaped Prometheus 0.0.4 exposition text for requests, latency, and tokens."""
        metrics = RouterMetrics()
        metrics.record(
            endpoint="primary",
            profile='chat"default',
            route="/v1/chat/completions",
            status_code=200,
            duration_sec=0.25,
            usage={"prompt": 10, "completion": 5},
        )
        metrics.record(
            endpoint="primary",
            profile='chat"default',
            route="/v1/chat/completions",
            status_code=502,
            duration_sec=0.1,
            upstream_error=True,
        )
        rendered = metrics.render_prometheus()
        assert "hao_router_up 1" in rendered
        assert 'profile="chat\\"default"' in rendered
        assert 'status_code="200"' in rendered
        assert 'status_code="502"' in rendered
        assert "hao_router_upstream_errors_total" in rendered
        assert "hao_router_tokens_total" in rendered


class TestLangfuseEmitter:
    async def test_disabled_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Disables emission cleanly when LANGFUSE_* environment variables are absent."""
        for key in ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
            monkeypatch.delenv(key, raising=False)
        async with httpx.AsyncClient() as http:
            emitter = LangfuseEmitter.from_env(http)
            assert emitter.enabled is False
            await emitter.emit_generation(
                endpoint="primary",
                profile="chat-default",
                route="/v1/chat/completions",
                model="m",
                status_code=200,
                duration_sec=0.1,
            )

    async def test_emits_and_respects_privacy(self) -> None:
        """Posts Basic-auth ingestion batch and omits prompt content unless enabled."""
        captured: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(
                (
                    str(request.url),
                    request.headers["authorization"],
                    json.loads(request.content),
                )
            )
            return httpx.Response(207, json={"successes": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            emitter = LangfuseEmitter(
                LangfuseConfig(
                    base_url="http://127.0.0.1:3010",
                    public_key="pk-test",
                    secret_key="sk-test",
                    log_content=False,
                ),
                http,
            )
            await emitter.emit_generation(
                endpoint="primary",
                profile="chat-default",
                route="/v1/chat/completions",
                model="muse",
                status_code=200,
                duration_sec=0.4,
                usage={"prompt": 12, "completion": 8},
                request_payload={"messages": [{"role": "user", "content": "secret"}]},
            )

        assert len(captured) == 1
        url, auth, body = captured[0]
        assert url == "http://127.0.0.1:3010/api/public/ingestion"
        assert auth.startswith("Basic ")
        assert "secret" not in json.dumps(body)

    async def test_swallows_http_errors(self) -> None:
        """Swallows Langfuse transport failures so routed requests remain unaffected."""

        def fail(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("langfuse down")

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as http:
            emitter = LangfuseEmitter(
                LangfuseConfig(
                    base_url="http://127.0.0.1:3010",
                    public_key="pk-test",
                    secret_key="sk-test",
                ),
                http,
            )
            await emitter.emit_generation(
                endpoint="primary",
                profile="chat-default",
                route="/v1/chat/completions",
                model="muse",
                status_code=200,
                duration_sec=0.1,
            )


class TestRouterTelemetryRoutes:
    async def test_metrics_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Requires Bearer auth on GET /metrics and exports counters after routed calls."""
        set_router_env(monkeypatch)

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                },
            )

        headers = {"Authorization": "Bearer router-secret"}
        async with make_router_client(handler) as client:
            unauth = await client.get("/metrics")
            assert unauth.status_code == 401

            chat = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={"model": "chat-default", "messages": []},
            )
            assert chat.status_code == 200

            resp = await client.get("/metrics", headers=headers)
        assert resp.status_code == 200
        assert "text/plain" in resp.headers["content-type"]
        assert "hao_router_up 1" in resp.text
        assert 'route="/v1/chat/completions",status_code="200"} 1' in resp.text
        assert 'kind="prompt"} 20' in resp.text
        assert 'kind="completion"} 10' in resp.text

    def test_contract_doc_labels_proposed(self) -> None:
        """Labels the HIR contract PROPOSED and HAO Layer 2 metrics AVAILABLE in the doc."""
        text = (REPO_ROOT / "docs" / "telemetry-contract.md").read_text(encoding="utf-8")
        normalized = " ".join(
            stripped for line in text.splitlines() if (stripped := line.lstrip(">").strip())
        )
        assert "PROPOSED (Layer 1)" in normalized
        assert "AVAILABLE (Layer 2)" in normalized
        assert "no implementation of the named `hir_*` counters was found" in normalized
        assert "hao_router_up" in normalized


class TestObservabilityDefaults:
    def test_default_scrape_jobs_exclude_hir(self) -> None:
        """Default prometheus.yml scrapes only itself and alertmanager, with HIR commented."""
        path = REPO_ROOT / "apps" / "observability" / "prometheus.yml"
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)
        assert [job["job_name"] for job in parsed["scrape_configs"]] == [
            "prometheus",
            "alertmanager",
        ]
        active = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        ]
        assert not any("home-inference-rig" in line for line in active)
        assert any(
            "home-inference-rig" in line for line in path.read_text(encoding="utf-8").splitlines()
        )

    def test_hir_alerts_commented_by_default(self) -> None:
        """Only the HAO alert group is active; the HIR group stays a commented sample."""
        path = REPO_ROOT / "apps" / "observability" / "alerts.yml"
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)
        assert [group["name"] for group in parsed["groups"]] == ["hao-layer2-router"]
        active = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        ]
        assert not any("hir_" in line for line in active)
        assert any(
            "hir-layer1-rig" in line for line in path.read_text(encoding="utf-8").splitlines()
        )

    def test_hao_metrics_available_without_hir(self) -> None:
        """Fresh HAO metrics render hao_router_up with no requests and no hir_ series."""
        rendered = RouterMetrics().render_prometheus()
        assert "hao_router_up 1" in rendered
        assert "hir_" not in rendered

    def test_contract_doc_exists(self) -> None:
        """Verifies versioned Layer 1 contract spec documents modalities and usage.db schema."""
        doc: Path = REPO_ROOT / "docs" / "telemetry-contract.md"
        assert doc.is_file()
        text = doc.read_text(encoding="utf-8")
        for token in (
            "hir_llm_tokens_total",
            "hir_image_generated_total",
            "hir_embedding_tokens_total",
            "hir_rerank_queries_total",
            "hir_systemone_requests_total",
            "hir_tts_audio_seconds_total",
            "hir_stt_audio_seconds_total",
            "CREATE TABLE IF NOT EXISTS usage_events",
            "CREATE TABLE IF NOT EXISTS model_totals",
        ):
            assert token in text
