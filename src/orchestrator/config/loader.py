"""YAML config loading and secret environment variable checks."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from dotenv import dotenv_values

from orchestrator.config.models import SettingsConfig


def load_settings(path: Path) -> SettingsConfig:
    """Parse and validate ``settings.yaml``."""
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Expected YAML mapping at root of {path}")
    return SettingsConfig.model_validate(data)


def validate_settings(
    settings_path: Path,
    env_file: Path | None = None,
    *,
    allow_missing_secrets: bool = False,
) -> tuple[SettingsConfig, list[str]]:
    """Load ``settings.yaml`` and check required secret environment variables."""
    settings = load_settings(settings_path)
    env_values: dict[str, str | None] = {}
    if env_file is not None and env_file.is_file():
        env_values = dotenv_values(env_file)

    required_vars: list[str] = ["ROUTER_API_KEY"]
    for endpoint in settings.endpoints.values():
        if endpoint.api_key_env and endpoint.api_key_env not in required_vars:
            required_vars.append(endpoint.api_key_env)

    missing = [var for var in required_vars if not (os.environ.get(var) or env_values.get(var))]
    if missing and not allow_missing_secrets:
        raise RuntimeError(f"Missing required secret environment variable: {missing[0]}")

    return settings, missing
