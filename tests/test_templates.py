"""Smoke tests for the unified block-style settings.example.yaml template."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_settings_example_is_valid_block_yaml() -> None:
    raw = (REPO_ROOT / "settings.example.yaml").read_text(encoding="utf-8")
    assert "{" not in raw and "}" not in raw

    data: Any = yaml.safe_load(raw)
    assert isinstance(data, dict)
    assert {"router", "endpoints", "profiles", "apps", "clients", "modules"}.issubset(data.keys())
    assert data["router"]["listen"] == "127.0.0.1:4000"
    assert "primary" in data["endpoints"]
    assert "remote-rig-b" not in data["endpoints"]
    assert "anthropic" not in data["endpoints"]
    assert data["profiles"]["supervisor"]["endpoint"] == "primary"
    assert "stack" not in data["apps"]["observability"]
    assert "provider_profile" not in data["modules"]["comfyui"]
