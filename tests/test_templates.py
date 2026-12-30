"""Smoke tests for the simplified settings.example.yaml and .env.example templates."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_settings_example_matches_minimal_schema() -> None:
    raw = (REPO_ROOT / "settings.example.yaml").read_text(encoding="utf-8")

    data: Any = yaml.safe_load(raw)
    assert isinstance(data, dict)
    assert set(data.keys()) == {"router", "endpoints", "profiles", "apps", "clients", "modules"}

    assert data["router"] == {"listen": "127.0.0.1:4000"}

    env_keys = {
        line.split("=", 1)[0].strip()
        for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert set(data["endpoints"].keys()) == {"primary", "openrouter"}
    for endpoint in data["endpoints"].values():
        assert set(endpoint.keys()) == {"base_url", "api_key_env"}
        assert endpoint["api_key_env"] in env_keys

    assert data["profiles"]["supervisor"]["endpoint"] == "primary"
    assert data["profiles"]["comfyui"]["path"] == "/upstream/comfyui"

    assert all(isinstance(enabled, bool) for enabled in data["apps"].values())
    assert all(isinstance(enabled, bool) for enabled in data["clients"].values())
    assert data["modules"]["remotion"] == {"enabled": True, "listen": "127.0.0.1:3001"}
    assert data["modules"]["comfyui"] == {"enabled": True}
