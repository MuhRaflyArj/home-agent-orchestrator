"""Tests for router service template rendering and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.services import (
    LAUNCHD_TEMPLATE,
    SYSTEMD_TEMPLATE,
    build_substitutions,
    render_template,
)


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
