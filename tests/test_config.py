"""Tests for minimal Pydantic v2 settings schema and hao config check."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from orchestrator.cli import app
from orchestrator.config import (
    SettingsConfig,
    load_settings,
    parse_loopback_listen,
    validate_settings,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


class TestSettingsConfig:
    def test_example_file(self) -> None:
        """Loads settings.example.yaml with expected endpoints, profiles, and toggles."""
        settings = load_settings(REPO_ROOT / "settings.example.yaml")

        assert settings.router.listen == "127.0.0.1:4000"
        assert set(settings.endpoints.keys()) == {"primary", "openrouter"}
        assert settings.profiles["supervisor"].endpoint == "primary"
        assert settings.profiles["comfyui"].path == "/upstream/comfyui"
        assert settings.apps["qdrant"] is False
        assert settings.clients["hermes"] is True
        assert settings.modules.remotion.listen == "127.0.0.1:3001"
        assert settings.modules.comfyui.enabled is True

    @pytest.mark.parametrize(
        "bad_listen",
        ["0.0.0.0:4000", "localhost:4000", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:70000"],
    )
    def test_bad_listen(self, bad_listen: str) -> None:
        """Rejects non-loopback hosts and invalid ports for router and remotion."""
        with pytest.raises(ValueError):
            parse_loopback_listen(bad_listen)

        base = {
            "endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}},
            "profiles": {"chat-default": {"endpoint": "primary", "model": "m"}},
        }
        with pytest.raises(ValidationError):
            SettingsConfig.model_validate({**base, "router": {"listen": bad_listen}})

        with pytest.raises(ValidationError):
            SettingsConfig.model_validate({**base, "modules": {"remotion": {"listen": bad_listen}}})

    def test_unknown_endpoint(self) -> None:
        """Rejects profiles referencing an endpoint not defined in endpoints."""
        with pytest.raises(ValidationError, match="unknown endpoints"):
            SettingsConfig.model_validate(
                {
                    "endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}},
                    "profiles": {"chat-default": {"endpoint": "missing", "model": "foo"}},
                }
            )

    def test_profile_target(self) -> None:
        """Requires each profile to set exactly one of model or path."""
        base = {"endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}}}
        with pytest.raises(ValidationError):
            SettingsConfig.model_validate({**base, "profiles": {"bad": {"endpoint": "primary"}}})

        with pytest.raises(ValidationError):
            SettingsConfig.model_validate(
                {
                    **base,
                    "profiles": {
                        "bad": {
                            "endpoint": "primary",
                            "model": "x",
                            "path": "/upstream/comfyui",
                        }
                    },
                }
            )


class TestConfigCheck:
    def test_missing_secret(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Raises RuntimeError when required secrets are missing and not allowed."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=secret-value\n", encoding="utf-8")

        with pytest.raises(RuntimeError, match="PRIMARY_API_KEY"):
            validate_settings(
                REPO_ROOT / "settings.example.yaml",
                env_file=env_file,
                allow_missing_secrets=False,
            )

    def test_cli_check(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Warns on missing secrets without printing secret values."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=secret-value\n", encoding="utf-8")

        result = runner.invoke(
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
