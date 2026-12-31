"""Pluggable verification check runners for shell, media, and optional browser checks.

A check's working directory confines relative paths only; shell checks run as
the current user with full filesystem access, so cwd gives no isolation.
Shell access is explicit opt-in (allow_shell=True; default False)
and subprocess env is allowlisted, not inherited.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import math
import os
import signal
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from orchestrator.queue.models import CheckSpec

# Only these parent vars are inherited by worker/check subprocesses; secrets
# and other parent vars (e.g. DB passwords, tracing keys) are dropped.
ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "SHELL")


def sanitized_env() -> dict[str, str]:
    """Return a copy of os.environ filtered to ENV_ALLOWLIST."""
    return {name: os.environ[name] for name in ENV_ALLOWLIST if name in os.environ}


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    """Result returned by a single verification check execution."""

    name: str
    kind: str
    passed: bool
    summary: str
    artifact: Path | None = None


class CheckRunner(Protocol):
    """Protocol implemented by verification check runners."""

    async def run(self, spec: CheckSpec, cwd: Path, outputs_dir: Path) -> CheckOutcome:
        """Execute a single check specification and return its outcome."""
        ...


def _summarize(stdout: bytes, stderr: bytes, fallback: str) -> str:
    text = (stderr or stdout).decode("utf-8", errors="replace").strip()
    if not text:
        return fallback
    line = " ".join(text.splitlines())
    return line if len(line) <= 240 else f"{line[:237]}..."


async def _wait_for_output(
    proc: asyncio.subprocess.Process,
    timeout_seconds: int,
    *,
    kill_group: bool = False,
) -> tuple[bytes, bytes] | None:
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        if kill_group:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.communicate(), timeout=5)
        return None


class ShellCheckRunner:
    """Run a shell verification command; allow_shell is explicit for trusted tasks."""

    def __init__(self, *, allow_shell: bool = False) -> None:
        self.allow_shell = allow_shell

    async def run(self, spec: CheckSpec, cwd: Path, outputs_dir: Path) -> CheckOutcome:
        """Execute spec.command via a shell subprocess with timeout enforcement."""
        del outputs_dir
        if not self.allow_shell:
            return CheckOutcome(
                spec.name, spec.kind, False, "Shell check disabled; enable allow_shell"
            )
        if not spec.command:
            return CheckOutcome(spec.name, spec.kind, False, "Shell check requires command")
        try:
            proc = await asyncio.create_subprocess_shell(
                spec.command,
                cwd=cwd,
                env=sanitized_env(),
                start_new_session=True,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            return CheckOutcome(spec.name, spec.kind, False, f"Failed to start command: {exc}")

        output = await _wait_for_output(proc, spec.timeout_seconds, kill_group=True)
        if output is None:
            return CheckOutcome(
                spec.name,
                spec.kind,
                False,
                f"Timed out after {spec.timeout_seconds}s",
            )
        stdout, stderr = output
        if proc.returncode == 0:
            return CheckOutcome(
                spec.name,
                spec.kind,
                True,
                _summarize(stdout, stderr, "Passed"),
            )
        return CheckOutcome(
            spec.name,
            spec.kind,
            False,
            _summarize(stdout, stderr, f"Exited with code {proc.returncode}"),
        )


class MediaCheckRunner:
    """Validate a workspace media file using ffprobe duration probing."""

    async def run(self, spec: CheckSpec, cwd: Path, outputs_dir: Path) -> CheckOutcome:
        """Probe spec.target inside cwd with ffprobe and verify valid duration JSON."""
        del outputs_dir
        if not spec.target:
            return CheckOutcome(spec.name, spec.kind, False, "Media check requires target")

        root = cwd.resolve()
        target = (root / spec.target).resolve()
        if not target.is_relative_to(root):
            return CheckOutcome(
                spec.name,
                spec.kind,
                False,
                f"Target escapes workspace: {spec.target}",
            )
        if not target.is_file():
            return CheckOutcome(
                spec.name,
                spec.kind,
                False,
                f"Target file not found: {spec.target}",
            )

        try:
            proc = await asyncio.create_subprocess_exec(
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(target),
                env=sanitized_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return CheckOutcome(spec.name, spec.kind, False, "ffprobe is not installed")
        except OSError as exc:
            return CheckOutcome(spec.name, spec.kind, False, f"Failed to run ffprobe: {exc}")

        output = await _wait_for_output(proc, spec.timeout_seconds)
        if output is None:
            return CheckOutcome(
                spec.name,
                spec.kind,
                False,
                f"ffprobe timed out after {spec.timeout_seconds}s",
            )
        stdout, stderr = output
        if proc.returncode != 0:
            return CheckOutcome(
                spec.name,
                spec.kind,
                False,
                _summarize(stdout, stderr, f"ffprobe exited with code {proc.returncode}"),
            )

        try:
            payload = json.loads(stdout.decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, ValueError):
            return CheckOutcome(spec.name, spec.kind, False, "ffprobe returned invalid JSON")
        if not isinstance(payload, dict):
            return CheckOutcome(spec.name, spec.kind, False, "ffprobe returned invalid JSON")

        fmt = payload.get("format")
        raw_duration = fmt.get("duration") if isinstance(fmt, dict) else None
        if raw_duration is None:
            return CheckOutcome(spec.name, spec.kind, False, "ffprobe output missing duration")
        try:
            duration = float(raw_duration)
        except (TypeError, ValueError):
            return CheckOutcome(spec.name, spec.kind, False, "ffprobe returned invalid duration")
        if not math.isfinite(duration) or duration <= 0:
            return CheckOutcome(spec.name, spec.kind, False, "ffprobe returned invalid duration")

        return CheckOutcome(
            spec.name,
            spec.kind,
            True,
            f"Media ok (duration={duration:.2f}s)",
        )


class BrowserCheckRunner:
    """Capture a page screenshot using optional Playwright browser automation."""

    async def run(self, spec: CheckSpec, cwd: Path, outputs_dir: Path) -> CheckOutcome:
        """Navigate to an http or https target and save a PNG screenshot."""
        del cwd
        if not spec.target:
            return CheckOutcome(spec.name, spec.kind, False, "Browser check requires target")

        parsed = urlparse(spec.target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return CheckOutcome(
                spec.name,
                spec.kind,
                False,
                f"Browser check target must use http or https: {spec.target}",
            )

        try:
            playwright_api = importlib.import_module("playwright.async_api")
        except ImportError:
            return CheckOutcome(spec.name, spec.kind, False, "Playwright is not installed")

        outputs_dir.mkdir(parents=True, exist_ok=True)
        out_root = outputs_dir.resolve()
        screenshot = (out_root / f"{spec.name}.png").resolve()
        if not screenshot.is_relative_to(out_root):
            return CheckOutcome(
                spec.name,
                spec.kind,
                False,
                f"Screenshot path escapes outputs directory: {spec.name}",
            )
        try:
            async with playwright_api.async_playwright() as pw:
                browser = await pw.chromium.launch(env=sanitized_env())
                try:
                    page = await browser.new_page()
                    await page.goto(spec.target, timeout=spec.timeout_seconds * 1000)
                    await page.screenshot(path=str(screenshot))
                finally:
                    await browser.close()
        except Exception as exc:
            return CheckOutcome(spec.name, spec.kind, False, f"Browser check failed: {exc}")

        return CheckOutcome(
            spec.name,
            spec.kind,
            True,
            f"Saved screenshot to {screenshot.name}",
            artifact=screenshot,
        )


async def run_checks(
    specs: Sequence[CheckSpec],
    cwd: Path,
    outputs_dir: Path,
    runners: Mapping[str, CheckRunner] | None = None,
    *,
    allow_shell: bool = False,
) -> list[CheckOutcome]:
    """Run check specifications sequentially using the configured runner mapping."""
    active_runners: Mapping[str, CheckRunner] = (
        runners
        if runners is not None
        else {
            "shell": ShellCheckRunner(allow_shell=allow_shell),
            "media": MediaCheckRunner(),
            "browser": BrowserCheckRunner(),
        }
    )
    outcomes: list[CheckOutcome] = []
    for spec in specs:
        runner = active_runners.get(spec.kind)
        if runner is None:
            outcomes.append(
                CheckOutcome(
                    spec.name,
                    spec.kind,
                    False,
                    f"No runner registered for check kind: {spec.kind}",
                )
            )
            continue
        outcomes.append(await runner.run(spec, cwd, outputs_dir))
    return outcomes
