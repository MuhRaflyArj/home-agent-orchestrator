"""Optional hard per-task USD budget circuit breaker keyed by ``(task_id, endpoint)``."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass

from orchestrator.config.models import EndpointConfig, ModelPricing
from router.client import UsageMetrics


class BudgetExceededError(RuntimeError):
    """Raised when a task has reached or exceeded its endpoint USD budget."""

    def __init__(
        self,
        task_id: str,
        endpoint: str,
        spent_usd: float,
        limit_usd: float,
    ) -> None:
        self.task_id = task_id
        self.endpoint = endpoint
        self.spent_usd = spent_usd
        self.limit_usd = limit_usd
        super().__init__(
            f"Budget exceeded for task {task_id!r} on endpoint {endpoint!r}: "
            f"${spent_usd:.6f} >= ${limit_usd:.6f}"
        )


@dataclass(frozen=True, slots=True)
class TaskSpendSnapshot:
    """Cumulative spend and token totals for one ``(task_id, endpoint)`` pair."""

    task_id: str
    endpoint: str
    spent_usd: float
    limit_usd: float | None
    prompt_tokens: int
    completion_tokens: int
    request_count: int


@dataclass(slots=True)
class _LedgerEntry:
    spent_usd: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    request_count: int = 0


def compute_cost_usd(
    endpoint_name: str,
    model: str | None,
    usage: UsageMetrics,
    pricing_table: Mapping[str, ModelPricing],
) -> float:
    """Compute request USD cost from upstream cost or configured pricing table."""
    if usage.cost_usd is not None:
        return max(0.0, usage.cost_usd)
    if not model:
        return 0.0
    pricing = pricing_table.get(f"{endpoint_name}/{model}") or pricing_table.get(model)
    if pricing is None:
        return 0.0
    input_cost = (usage.prompt_tokens / 1_000_000.0) * pricing.input_per_1m_usd
    output_cost = (usage.completion_tokens / 1_000_000.0) * pricing.output_per_1m_usd
    return max(0.0, input_cost + output_cost)


def resolve_effective_limit(
    endpoint_cfg: EndpointConfig,
    header_budget_override: float | None,
) -> float | None:
    """Return the stricter of endpoint budget and optional per-request header override."""
    endpoint_limit = endpoint_cfg.budget_usd_per_task
    if endpoint_limit is None:
        return header_budget_override
    if header_budget_override is None:
        return endpoint_limit
    return min(endpoint_limit, header_budget_override)


class TaskBudgetTracker:
    """In-memory per-task spend ledger enforcing optional hard pre-dispatch cutoffs."""

    def __init__(self, pricing_table: Mapping[str, ModelPricing] | None = None) -> None:
        self._pricing: dict[str, ModelPricing] = dict(pricing_table or {})
        self._entries: dict[tuple[str, str], _LedgerEntry] = {}
        self._lock = asyncio.Lock()

    async def check_allowed(
        self,
        task_id: str | None,
        endpoint_name: str,
        endpoint_cfg: EndpointConfig,
        header_budget_override: float | None = None,
    ) -> None:
        """Raise ``BudgetExceededError`` if task spend has reached the effective cap."""
        if not task_id:
            return
        limit = resolve_effective_limit(endpoint_cfg, header_budget_override)
        if limit is None:
            return
        async with self._lock:
            entry = self._entries.get((task_id, endpoint_name))
            spent = entry.spent_usd if entry is not None else 0.0
        if spent >= limit:
            raise BudgetExceededError(task_id, endpoint_name, spent, limit)

    async def record_usage(
        self,
        task_id: str | None,
        endpoint_name: str,
        model: str | None,
        usage: UsageMetrics,
        endpoint_cfg: EndpointConfig,
        header_budget_override: float | None = None,
    ) -> TaskSpendSnapshot | None:
        """Record tokens and USD cost for a completed request or stream."""
        if not task_id:
            return None
        cost = compute_cost_usd(endpoint_name, model, usage, self._pricing)
        limit = resolve_effective_limit(endpoint_cfg, header_budget_override)
        async with self._lock:
            key = (task_id, endpoint_name)
            entry = self._entries.get(key)
            if entry is None:
                entry = _LedgerEntry()
                self._entries[key] = entry
            entry.spent_usd += cost
            entry.prompt_tokens += usage.prompt_tokens
            entry.completion_tokens += usage.completion_tokens
            entry.request_count += 1
            return TaskSpendSnapshot(
                task_id=task_id,
                endpoint=endpoint_name,
                spent_usd=entry.spent_usd,
                limit_usd=limit,
                prompt_tokens=entry.prompt_tokens,
                completion_tokens=entry.completion_tokens,
                request_count=entry.request_count,
            )

    async def get_task_spend(
        self,
        task_id: str,
        endpoints: Mapping[str, EndpointConfig] | None = None,
    ) -> dict[str, TaskSpendSnapshot]:
        """Return cumulative per-endpoint spend snapshots for ``task_id``."""
        async with self._lock:
            result: dict[str, TaskSpendSnapshot] = {}
            for (entry_task_id, endpoint_name), entry in self._entries.items():
                if entry_task_id != task_id:
                    continue
                limit = (
                    endpoints[endpoint_name].budget_usd_per_task
                    if endpoints and endpoint_name in endpoints
                    else None
                )
                result[endpoint_name] = TaskSpendSnapshot(
                    task_id=task_id,
                    endpoint=endpoint_name,
                    spent_usd=entry.spent_usd,
                    limit_usd=limit,
                    prompt_tokens=entry.prompt_tokens,
                    completion_tokens=entry.completion_tokens,
                    request_count=entry.request_count,
                )
            return result
