"""YAML config loading and secret environment variable checks."""

from __future__ import annotations

import os
import re
from pathlib import Path

import yaml
from dotenv import load_dotenv

from orchestrator.config.models import SettingsConfig

# Example values from .env.example, e.g. <token_here> or <secret_here>.
_PLACEHOLDER_RE = re.compile(r"^<[^<>]*>$")


def is_placeholder_secret(value: str) -> bool:
    """Return True if a secret value is empty, whitespace-only, or an example placeholder."""
    stripped = value.strip()
    return not stripped or bool(_PLACEHOLDER_RE.match(stripped))


_is_placeholder = is_placeholder_secret


def load_settings(path: Path) -> SettingsConfig:
    """Parse and validate ``settings.yaml`` template structure only.

    This checks schema, endpoints, profiles, and listen addresses. It does
    not read environment variables or require secret values; use
    ``validate_settings`` for that separate, real-environment check.
    """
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
    """Load ``settings.yaml`` and check required secret environment variables.

    Only ``ROUTER_API_KEY`` and the ``api_key_env`` values for endpoints
    actually referenced by a profile are required. Unused endpoints, such as
    ``openrouter`` in ``settings.example.yaml`` when no profile uses it, need
    no key. Values left as example placeholders (``<token_here>``) count as
    unset. Note: HAO's ``PRIMARY_API_KEY`` should match home-inference-rig's
    (HIR) ``SERVER_API_KEY`` for the primary endpoint.

    Returns the settings and the names of missing or placeholder variables.
    Raises ``RuntimeError`` for the first such variable unless
    ``allow_missing_secrets`` is set, in which case all are reported.
    """
    settings = load_settings(settings_path)
    if env_file is not None and env_file.is_file():
        load_dotenv(env_file, override=False)

    active_endpoints = {profile.endpoint for profile in settings.profiles.values()}
    required_vars: list[str] = ["ROUTER_API_KEY"]
    for name, endpoint in settings.endpoints.items():
        if (
            name in active_endpoints
            and endpoint.api_key_env
            and endpoint.api_key_env not in required_vars
        ):
            required_vars.append(endpoint.api_key_env)

    values: dict[str, str] = {}
    problems: list[str] = []
    for var in required_vars:
        value = os.environ.get(var, "").strip()
        values[var] = value
        if is_placeholder_secret(value):
            problems.append(var)
    if problems and not allow_missing_secrets:
        first = problems[0]
        if values[first]:
            message = (
                f"Placeholder value for required secret environment variable: {first}; "
                "replace the example placeholder with a real value"
            )
        else:
            message = f"Missing required secret environment variable: {first}"
        if first == "PRIMARY_API_KEY":
            message += "; PRIMARY_API_KEY should match home-inference-rig (HIR) SERVER_API_KEY"
        raise RuntimeError(message)

    return settings, problems
