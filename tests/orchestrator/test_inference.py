"""Tests for the scheduled HIR inference read timeout."""

from __future__ import annotations

import httpx
import pytest

from conftest import make_test_settings
from orchestrator.inference import inference_timeout
from router.app import create_app


class TestInferenceTimeout:
    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Preserves the caller's default timeout when the variable is absent."""
        monkeypatch.delenv("HAO_INFERENCE_TIMEOUT_SECONDS", raising=False)
        timeout = inference_timeout(120.0)
        assert timeout == httpx.Timeout(120.0)

    def test_default_when_blank(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Treats an empty or whitespace-only setting as omitted."""
        for value in ("", "   "):
            monkeypatch.setenv("HAO_INFERENCE_TIMEOUT_SECONDS", value)
            assert inference_timeout(600.0) == httpx.Timeout(600.0)

    def test_read_timeout_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Applies the configured budget only to reads, leaving other limits intact."""
        monkeypatch.setenv("HAO_INFERENCE_TIMEOUT_SECONDS", " 5200 ")
        timeout = inference_timeout(600.0)
        assert timeout.read == 5200.0
        assert timeout.connect == 600.0
        assert timeout.write == 600.0
        assert timeout.pool == 600.0

    @pytest.mark.parametrize(
        "value",
        ["abc", "true", "0", "-1", "nan", "inf", "-inf"],
    )
    def test_invalid_value_fails_fast(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        """Rejects malformed or non-positive values with a clear error."""
        monkeypatch.setenv("HAO_INFERENCE_TIMEOUT_SECONDS", value)
        with pytest.raises(ValueError, match="HAO_INFERENCE_TIMEOUT_SECONDS"):
            inference_timeout(600.0)

    def test_router_startup_rejects_invalid_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Surfaces invalid timeout configuration when the router app is created."""
        monkeypatch.setenv("HAO_INFERENCE_TIMEOUT_SECONDS", "nope")
        with pytest.raises(ValueError, match="HAO_INFERENCE_TIMEOUT_SECONDS"):
            create_app(make_test_settings())
