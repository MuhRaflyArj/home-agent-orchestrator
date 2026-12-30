"""Tests for unified Pydantic v2 settings schema, secret resolver, and hao config check."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from orchestrator.cli import app
from orchestrator.config import (
    MissingSecretError,
    SecretResolver,
    SettingsConfig,
    load_settings,
    parse_loopback_listen,
    validate_settings,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


def test_settings_example_validates() -> None:
    settings = load_settings(REPO_ROOT / "settings.example.yaml")

    assert "primary" in settings.endpoints
    assert "remote-rig-b" not in settings.endpoints
    assert "anthropic" not in settings.endpoints
    assert settings.profiles["chat-default"].model == "muse-glimmer-30b"
    assert settings.profiles["code-worker"].model == "qwen4-35b"
    assert settings.profiles["supervisor"].endpoint == "primary"
    assert settings.profiles["supervisor"].model == "muse-glimmer-30b"
    assert settings.profiles["image"].model == "flux"
    assert settings.profiles["comfyui"].endpoint_path == "/upstream/comfyui"

    assert settings.router.listen == "127.0.0.1:4000"
    assert settings.apps.qdrant.enabled is False
    assert settings.apps.ntfy.enabled is False
    assert settings.apps.observability.enabled is False
    assert settings.modules.remotion.worker_listen == "127.0.0.1:3001"
    assert settings.modules.comfyui.enabled is True


@pytest.mark.parametrize(
    "bad_listen",
    ["0.0.0.0:4000", "localhost:4000", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:70000"],
)
def test_loopback_listen_rejects_non_loopback_or_invalid_port(bad_listen: str) -> None:
    with pytest.raises(ValueError):
        parse_loopback_listen(bad_listen)

    base = {
        "endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}},
        "profiles": {"chat-default": {"endpoint": "primary", "model": "m"}},
    }
    with pytest.raises(ValidationError):
        SettingsConfig.model_validate({**base, "router": {"listen": bad_listen}})

    with pytest.raises(ValidationError):
        SettingsConfig.model_validate(
            {**base, "modules": {"remotion": {"worker_listen": bad_listen}}}
        )


def test_profile_rejects_unknown_endpoint() -> None:
    with pytest.raises(ValidationError, match="unknown endpoints"):
        SettingsConfig.model_validate(
            {
                "endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}},
                "profiles": {"chat-default": {"endpoint": "missing", "model": "foo"}},
            }
        )


def test_profile_requires_exactly_one_target() -> None:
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
                        "endpoint_path": "/upstream/comfyui",
                    }
                },
            }
        )


def test_secret_resolver_handles_env_precedence_and_placeholders(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ROUTER_API_KEY=<token_here>\nPRIMARY_API_KEY=from-file\nEMPTY_KEY=\n",
        encoding="utf-8",
    )
    resolver = SecretResolver(env_file=env_file, environ={"PRIMARY_API_KEY": "from-env"})

    assert resolver.get("ROUTER_API_KEY") is None
    assert resolver.get("EMPTY_KEY") is None
    assert resolver.get("PRIMARY_API_KEY") == "from-env"
    with pytest.raises(MissingSecretError, match="ROUTER_API_KEY"):
        resolver.require("ROUTER_API_KEY")


def test_validate_settings_and_cli_check(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("ROUTER_API_KEY=secret-value\n", encoding="utf-8")

    with pytest.raises(MissingSecretError):
        validate_settings(
            REPO_ROOT / "settings.example.yaml",
            env_file=env_file,
            allow_missing_secrets=False,
        )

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


def test_router_cli_rejects_non_loopback_host() -> None:
    result = runner.invoke(
        app,
        [
            "router",
            "--host",
            "0.0.0.0",
            "--settings",
            str(REPO_ROOT / "settings.example.yaml"),
        ],
    )
    assert result.exit_code == 1
    assert "127.0.0.1" in result.output
