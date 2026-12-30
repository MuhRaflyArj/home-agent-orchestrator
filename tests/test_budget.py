"""Tests for the optional hard per-task USD budget circuit breaker."""

from __future__ import annotations

import pytest

from orchestrator.config.models import EndpointConfig, ModelPricing
from router.budget import BudgetExceededError, TaskBudgetTracker, compute_cost_usd
from router.client import UsageMetrics


def test_compute_cost_prefers_upstream_cost_then_pricing_table() -> None:
    pricing = {
        "openrouter/anthropic/claude-sonnet-4": ModelPricing(
            input_per_1m_usd=3.0,
            output_per_1m_usd=15.0,
        ),
        "gpt-4o-mini": ModelPricing(input_per_1m_usd=0.15, output_per_1m_usd=0.60),
    }

    assert compute_cost_usd(
        "openrouter",
        "anthropic/claude-sonnet-4",
        UsageMetrics(prompt_tokens=1000, completion_tokens=500, cost_usd=0.042),
        pricing,
    ) == pytest.approx(0.042)
    assert compute_cost_usd(
        "openrouter",
        "anthropic/claude-sonnet-4",
        UsageMetrics(prompt_tokens=1_000_000, completion_tokens=1_000_000),
        pricing,
    ) == pytest.approx(18.0)
    assert compute_cost_usd(
        "openai",
        "gpt-4o-mini",
        UsageMetrics(prompt_tokens=1_000_000, completion_tokens=0),
        pricing,
    ) == pytest.approx(0.15)
    assert (
        compute_cost_usd(
            "primary",
            "muse-glimmer-30b",
            UsageMetrics(prompt_tokens=5000, completion_tokens=1000),
            pricing,
        )
        == 0.0
    )


async def test_budget_tracker_hard_cutoff_and_task_isolation() -> None:
    pricing = {
        "openrouter/anthropic/claude-sonnet-4": ModelPricing(
            input_per_1m_usd=10.0,
            output_per_1m_usd=20.0,
        )
    }
    tracker = TaskBudgetTracker(pricing)
    cloud_cfg = EndpointConfig(
        base_url="https://openrouter.ai/api/v1",
        budget_usd_per_task=0.10,
    )

    await tracker.check_allowed("task-a", "openrouter", cloud_cfg)
    snap = await tracker.record_usage(
        "task-a",
        "openrouter",
        "anthropic/claude-sonnet-4",
        UsageMetrics(prompt_tokens=10_000, completion_tokens=0),
        cloud_cfg,
    )
    assert snap is not None
    assert snap.spent_usd == pytest.approx(0.10)

    with pytest.raises(BudgetExceededError) as exc_info:
        await tracker.check_allowed("task-a", "openrouter", cloud_cfg)
    assert exc_info.value.task_id == "task-a"
    assert exc_info.value.endpoint == "openrouter"
    assert exc_info.value.limit_usd == pytest.approx(0.10)

    await tracker.record_usage(
        "task-b",
        "openrouter",
        "anthropic/claude-sonnet-4",
        UsageMetrics(prompt_tokens=2_000, completion_tokens=0),
        cloud_cfg,
    )
    await tracker.check_allowed("task-b", "openrouter", cloud_cfg, header_budget_override=0.05)
    with pytest.raises(BudgetExceededError):
        await tracker.check_allowed("task-b", "openrouter", cloud_cfg, header_budget_override=0.02)

    spend_a = await tracker.get_task_spend("task-a", {"openrouter": cloud_cfg})
    assert spend_a["openrouter"].request_count == 1
