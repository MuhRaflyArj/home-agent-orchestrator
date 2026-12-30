"""Shared pytest fixtures and helpers mirroring the src/ package layout."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from orchestrator.config import SettingsConfig
from router.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cli_runner() -> CliRunner:
    """Provide a fresh Typer CliRunner for CLI tests."""
    return CliRunner()


def make_test_settings() -> SettingsConfig:
    """Build a minimal SettingsConfig covering primary and openrouter endpoints."""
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


def set_router_env(
    monkeypatch: pytest.MonkeyPatch, router_key: str | None = "router-secret"
) -> None:
    """Populate router and endpoint API keys inside pytest monkeypatch scope."""
    if router_key is None:
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
    else:
        monkeypatch.setenv("ROUTER_API_KEY", router_key)
    monkeypatch.setenv("PRIMARY_API_KEY", "primary-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")


@asynccontextmanager
async def make_router_client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    settings: SettingsConfig | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """Yield an ASGI test client wired to a MockTransport and close both clients on exit."""
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(settings or make_test_settings(), http_client=mock_client)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:4000",
    ) as client:
        try:
            yield client
        finally:
            await mock_client.aclose()
