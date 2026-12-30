"""Tests for the hao Typer CLI commands."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import REPO_ROOT
from orchestrator.cli import app


class TestConfigCheckCli:
    def test_warns_missing_secrets(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Warns on missing secrets without printing secret values."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=secret-value\n", encoding="utf-8")

        result = cli_runner.invoke(
            app,
            [
                "config",
                "check",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(env_file),
                "--allow-missing-secrets",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "secret-value" not in result.output
        assert "missing secrets" in result.output
        assert "PRIMARY_API_KEY" in result.output


class TestRouterCli:
    def test_rejects_non_loopback(self, cli_runner: CliRunner) -> None:
        """Refuses to start when host is not 127.0.0.1."""
        result = cli_runner.invoke(
            app,
            ["router", "--host", "0.0.0.0", "--settings", str(REPO_ROOT / "settings.example.yaml")],
        )
        assert result.exit_code == 1
        assert "127.0.0.1" in result.output

    def test_rejects_missing_key(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Refuses to start when ROUTER_API_KEY is unset."""
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        result = cli_runner.invoke(
            app,
            [
                "router",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(env_file),
            ],
        )
        assert result.exit_code == 1
        assert "ROUTER_API_KEY" in result.output
