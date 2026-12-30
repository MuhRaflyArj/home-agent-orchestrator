"""Tests for router service templates and loopback provider smoke checks."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from orchestrator.checks_providers import check_router
from orchestrator.services import (
    LAUNCHD_TEMPLATE,
    SYSTEMD_TEMPLATE,
    build_substitutions,
    render_template,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestRouterServices:
    def test_render_templates(self) -> None:
        """Renders systemd and launchd templates with XML escaping for plist output."""
        subs = build_substitutions(
            repo_root=Path("/tmp/repo&test"),
            uv_bin="/usr/local/bin/uv",
            host="127.0.0.1",
            port=4000,
            settings_path=Path("/tmp/repo&test/settings.yaml"),
            env_file=Path("/tmp/repo&test/.env"),
            log_dir=Path("/tmp/logs"),
        )

        systemd = render_template(SYSTEMD_TEMPLATE, subs, xml=False)
        assert (
            "ExecStart=/usr/local/bin/uv run --locked hao router --host 127.0.0.1 --port 4000 "
            "--settings /tmp/repo&test/settings.yaml"
        ) in systemd
        assert "__" not in systemd

        plist = render_template(LAUNCHD_TEMPLATE, subs, xml=True)
        assert "/tmp/repo&amp;test" in plist
        assert "__" not in plist

    def test_rejects_non_loopback(self) -> None:
        """Refuses to render service templates for non-loopback hosts."""
        with pytest.raises(ValueError):
            build_substitutions(
                repo_root=Path("/tmp/repo"),
                uv_bin="uv",
                host="0.0.0.0",
                port=4000,
                settings_path=Path("/tmp/settings.yaml"),
                env_file=Path("/tmp/.env"),
                log_dir=Path("/tmp/logs"),
            )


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
