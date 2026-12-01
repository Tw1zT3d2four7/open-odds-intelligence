"""Deterministic quota-aware request planning.

Quota units remain provider-native. Cross-provider comparison is made only as a
fraction of each account's usable remaining allowance, never by pretending a
credit equals a request or datapoint.
"""
from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class RequestCandidate:
    provider: str
    quota_unit: str
    estimated_cost: int | None
    remaining: int | None
    reserve: int = 0
    marginal_coverage: float = 0.0
    priority: int = 100
    account_group: str | None = None


def plan_requests(task: str, sport: str, candidates: Iterable[RequestCandidate],
                  *, allow_multiple: bool = False) -> dict:
    """Rank viable requests by marginal coverage per fraction of usable quota.

    Unknown cost/balance and requests that breach the configured reserve fail
    closed. For multiple requests, each selected request must add positive
    marginal coverage; callers provide that value from observed coverage
    history/fixtures. Ties are stable and resolved by operator priority.
    """
    ranked = []
    rejected = []
    for item in candidates:
        reason = None
        if not item.provider or not item.quota_unit or item.quota_unit == "unknown":
            reason = "Provider quota unit is unknown."
        elif item.estimated_cost is None:
            reason = "Request cost is unknown; optional request is held."
        elif item.remaining is None:
            reason = "Account quota balance is unknown; optional request is held."
        elif item.estimated_cost < 0 or item.remaining < 0 or item.reserve < 0:
            reason = "Invalid quota estimate or reserve."
        elif item.marginal_coverage <= 0:
            reason = "No measurable marginal coverage is expected."
        elif item.estimated_cost > max(0, item.remaining - item.reserve):
            reason = "Estimated request cost would breach the account reserve."
        if reason:
            rejected.append({
                "provider": item.provider, "account_group": item.account_group,
                "reason": reason,
            })
            continue
        usable = max(1, item.remaining - item.reserve)
        quota_fraction = item.estimated_cost / usable
        efficiency = item.marginal_coverage / max(quota_fraction, 1e-9)
        ranked.append((efficiency, item.priority, item.provider, item, quota_fraction))

    ranked.sort(key=lambda row: (-row[0], row[1], row[2], row[3].account_group or ""))
    selected = []
    consumed = {}
    for row in ranked:
        score, _priority, _provider, item, fraction = row
        if not allow_multiple and selected:
            break
        budget_key = (item.provider, item.account_group, item.quota_unit)
        usable_budget = max(0, item.remaining - item.reserve)
        already_planned = consumed.get(budget_key, 0)
        if item.estimated_cost > usable_budget - already_planned:
            rejected.append({
                "provider": item.provider,
                "account_group": item.account_group,
                "reason": "Combined planned requests would breach the account reserve.",
            })
            continue
        selected.append(row)
        consumed[budget_key] = already_planned + item.estimated_cost
    return {
        "task": task,
        "sport": sport,
        "selected": [
            {
                "provider": item.provider,
                "account_group": item.account_group,
                "quota_unit": item.quota_unit,
                "estimated_cost": item.estimated_cost,
                "remaining": item.remaining,
                "reserve": item.reserve,
                "marginal_coverage": item.marginal_coverage,
                "quota_fraction": round(fraction, 8),
                "coverage_per_quota_fraction": round(score, 6),
                "reason": (
                    f"Highest marginal coverage per fraction of usable "
                    f"{item.provider} {item.quota_unit} allowance."
                ),
            }
            for score, _priority, _provider, item, fraction in selected
        ],
        "rejected": rejected,
        "reason": (
            "Selected the best quota-normalized marginal-coverage request."
            if selected else
            "No request passed capability, coverage, and quota-reserve checks."
        ),
    }
