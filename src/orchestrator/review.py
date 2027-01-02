"""Automated supervisor/decision-gate review and optional ntfy notifications."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from orchestrator.config import parse_loopback_listen
from orchestrator.inference import inference_timeout
from orchestrator.queue.models import TaskSpec


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    """Result of an automated or human review gate."""

    approved: bool
    reason: str
    source: str


def _validate_loopback_url(router_url: str) -> str:
    parsed = urlparse(router_url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None:
        raise ValueError(f"Router URL must be strictly http://127.0.0.1:<port>, got {router_url!r}")
    parse_loopback_listen(f"{parsed.hostname}:{parsed.port}")
    return router_url.rstrip("/")


def _to_bool(value: object) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "pass", "approve")
    return False


def _parse_verdict(text: str) -> ReviewDecision:
    cleaned = text.strip()
    try:
        data = json.loads(cleaned)
    except ValueError:
        upper = cleaned.upper()
        approved = upper.startswith("PASS") or upper.startswith("APPROVE")
        return ReviewDecision(approved=approved, reason=cleaned[:300], source="supervisor")
    if isinstance(data, dict):
        approved = _to_bool(data.get("approved", False))
        reason = str(data.get("reason", ""))[:300]
        return ReviewDecision(approved=approved, reason=reason, source="supervisor")
    return ReviewDecision(approved=False, reason="Unrecognized review output", source="supervisor")


async def run_automated_review(
    task: TaskSpec,
    router_url: str,
    api_key: str,
    *,
    worker_output: str,
    checks_summary: str,
    diff: str = "",
    http_client: httpx.AsyncClient | None = None,
) -> ReviewDecision:
    """Evaluate a job via decision-gate (/v1/systemone) or supervisor chat completion."""
    base_url = _validate_loopback_url(router_url)
    headers = {"Authorization": f"Bearer {api_key}"}
    owns_client = http_client is None
    client = (
        http_client
        if http_client is not None
        else httpx.AsyncClient(timeout=inference_timeout(120.0))
    )
    evidence = (
        f"Task: {task.title}\n"
        f"Checks:\n{checks_summary}\n"
        f"Worker output:\n{worker_output[:2000]}\n"
        f"Diff:\n{diff[:2000]}"
    )

    try:
        if task.decision_profile:
            resp = await client.post(
                f"{base_url}/v1/systemone",
                headers=headers,
                json={
                    "model": task.decision_profile,
                    "content": evidence,
                    "questions": [
                        {
                            "id": "approved",
                            "type": "noul",
                            "question": "Did the task pass checks and meet requirements?",
                        }
                    ],
                },
            )
            if resp.status_code >= 400:
                return ReviewDecision(
                    approved=False,
                    reason=f"Decision gate returned HTTP {resp.status_code}",
                    source="decision-gate",
                )
            try:
                body = resp.json()
            except ValueError:
                return ReviewDecision(
                    approved=False,
                    reason="Decision gate returned invalid JSON",
                    source="decision-gate",
                )
            if not isinstance(body, dict):
                return ReviewDecision(
                    approved=False,
                    reason="Decision gate returned invalid JSON",
                    source="decision-gate",
                )
            approved = (
                _to_bool(body.get("approved"))
                if "approved" in body
                else _to_bool(body.get("decision", ""))
            )
            reason = str(body.get("reason", body.get("decision", "decision-gate")))[:300]
            return ReviewDecision(approved=approved, reason=reason, source="decision-gate")

        resp = await client.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json={
                "model": task.supervisor_profile,
                "stream": False,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "Review the task output and return JSON "
                            '{"approved": true|false, "reason": "..."}.'
                        ),
                    },
                    {"role": "user", "content": evidence},
                ],
            },
        )
        if resp.status_code >= 400:
            return ReviewDecision(
                approved=False,
                reason=f"Supervisor returned HTTP {resp.status_code}",
                source="supervisor",
            )
        try:
            payload: Any = resp.json()
        except ValueError:
            return ReviewDecision(
                approved=False,
                reason="Supervisor returned invalid JSON",
                source="supervisor",
            )
        if not isinstance(payload, dict):
            return ReviewDecision(
                approved=False,
                reason="Supervisor returned invalid JSON",
                source="supervisor",
            )
        choices = payload.get("choices")
        content = ""
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message")
            if isinstance(msg, dict):
                content = str(msg.get("content") or "")
        return _parse_verdict(content)
    except httpx.HTTPError as exc:
        return ReviewDecision(approved=False, reason=str(exc)[:300], source="review")
    finally:
        if owns_client:
            await client.aclose()


async def notify_ntfy(
    ntfy_url: str,
    title: str,
    message: str,
    *,
    token: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> bool:
    """Send an optional push notification via HTTP POST to ntfy."""
    headers: dict[str, str] = {"Title": title}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    owns_client = http_client is None
    client = http_client if http_client is not None else httpx.AsyncClient(timeout=10.0)
    try:
        resp = await client.post(ntfy_url, content=message.encode("utf-8"), headers=headers)
        return resp.status_code < 400
    except httpx.HTTPError:
        return False
    finally:
        if owns_client:
            await client.aclose()
