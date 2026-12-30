"""Tests for loopback provider smoke checks."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from conftest import REPO_ROOT
from orchestrator.checks_providers import check_router


class TestProviderChecks:
    def test_rejects_non_loopback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Rejects non-loopback router URLs before making any HTTP requests."""
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=smoke-key\n", encoding="utf-8")

        with pytest.raises(ValueError, match="127.0.0.1"):
            check_router("http://0.0.0.0:4000", env_file, REPO_ROOT / "settings.example.yaml")

    def test_smoke_check(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verifies healthz 200, unauth 401, and auth 200 against the loopback router."""
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=smoke-key\n", encoding="utf-8")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/healthz":
                return httpx.Response(200, json={"status": "ok"})
            if request.headers.get("authorization") != "Bearer smoke-key":
                return httpx.Response(401, json={"detail": "unauthorized"})
            return httpx.Response(200, json={"data": [{"id": "chat-default"}]})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            lines = check_router(
                "http://127.0.0.1:4000",
                env_file,
                REPO_ROOT / "settings.example.yaml",
                client=client,
            )
        assert len(lines) == 3
        assert all(line.startswith("PASS:") for line in lines)
