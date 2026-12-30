"""YAML config loading, .env secret resolution, and validation helpers."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from dotenv import dotenv_values

from orchestrator.config.models import SettingsConfig

_PLACEHOLDER_VALUES = frozenset({"<token_here>", "<url_here>", "changeme", "replace_me"})


class MissingSecretError(RuntimeError):
    """Raised when a required secret environment variable is absent or a placeholder."""

    def __init__(self, env_var: str) -> None:
        self.env_var = env_var
        super().__init__(f"Missing required secret environment variable: {env_var}")


class SecretResolver:
    """Resolve secrets from process environment with optional ``.env`` fallback.

    Never prints or formats secret values in error messages or representations.
    """

    def __init__(
        self,
        env_file: Path | None = None,
        environ: dict[str, str] | None = None,
    ) -> None:
        file_values: dict[str, str | None] = {}
        if env_file is not None and env_file.is_file():
            file_values = dotenv_values(env_file)
        self._file_values = {k: v for k, v in file_values.items() if v is not None}
        self._environ = os.environ if environ is None else environ

    def get(self, name: str) -> str | None:
        """Return secret value if present and non-placeholder, else ``None``."""
        raw = self._environ.get(name)
        if raw is None:
            raw = self._file_values.get(name)
        if raw is None:
            return None
        cleaned = raw.strip()
        if not cleaned or cleaned.lower() in _PLACEHOLDER_VALUES:
            return None
        return cleaned

    def require(self, name: str) -> str:
        """Return secret value or raise ``MissingSecretError``."""
        value = self.get(name)
        if value is None:
            raise MissingSecretError(name)
        return value


@dataclass(frozen=True, slots=True)
class ConfigReport:
    """Summary returned by ``validate_settings``."""

    settings: SettingsConfig
    present_secrets: tuple[str, ...]
    missing_secrets: tuple[str, ...]


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected YAML mapping at root of {path}")
    return data


def load_settings(path: Path) -> SettingsConfig:
    """Parse and validate unified ``settings.yaml``."""
    return SettingsConfig.model_validate(_read_yaml_mapping(path))


def validate_settings(
    settings_path: Path,
    env_file: Path | None = None,
    *,
    allow_missing_secrets: bool = False,
) -> ConfigReport:
    """Load ``settings.yaml`` and inspect secret env var presence."""
    settings = load_settings(settings_path)
    resolver = SecretResolver(env_file=env_file)

    required_vars: list[str] = ["ROUTER_API_KEY"]
    for endpoint in settings.endpoints.values():
        if endpoint.api_key_env and endpoint.api_key_env not in required_vars:
            required_vars.append(endpoint.api_key_env)

    present: list[str] = []
    missing: list[str] = []
    for var in required_vars:
        if resolver.get(var) is not None:
            present.append(var)
        else:
            missing.append(var)

    if missing and not allow_missing_secrets:
        raise MissingSecretError(missing[0])

    return ConfigReport(
        settings=settings,
        present_secrets=tuple(present),
        missing_secrets=tuple(missing),
    )
