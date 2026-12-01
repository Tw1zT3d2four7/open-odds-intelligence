"""Provider-specific quota estimates grounded in adapter behavior and provider docs.

Estimates are upper bounds where providers bill only returned markets. TheRundown
uses response-dependent datapoints, so its preflight cost is intentionally unknown.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class QuotaEstimate:
    provider: str
    task: str
    unit: str
    minimum: int | None
    maximum: int | None
    confidence: str
    basis: str

    @property
    def is_bounded(self) -> bool:
        return self.minimum is not None and self.maximum is not None


def _count_csv(value) -> int:
    if isinstance(value, str):
        return len({part.strip() for part in value.split(",") if part.strip()})
    if value is None:
        return 0
    return len({str(part).strip() for part in value if str(part).strip()})


def estimate_quota_cost(
    provider: str,
    task: str,
    *,
    markets=None,
    regions=None,
    bookmakers=None,
    events: int = 0,
    prop_types: int = 0,
    alternate_types: int = 2,
    observed_cost: int | None = None,
) -> QuotaEstimate:
    """Estimate quota in the provider's native unit; never mix units.

    A provider-reported per-response cost overrides estimates. For endpoints
    billed by returned coverage, the minimum is zero and maximum is the
    documented/requested upper bound.
    """
    if observed_cost is not None:
        try:
            actual = max(0, int(observed_cost))
        except (TypeError, ValueError, OverflowError):
            actual = None
        if actual is not None:
            unit = {
                "therundown": "datapoints",
                "the_odds_api": "requests",
                "oddize": "credits",
                "oddslink": "requests",
            }.get(provider, "provider_units")
            return QuotaEstimate(
                provider, task, unit, actual, actual, "observed",
                "Authoritative provider-reported per-response usage.",
            )

    if provider == "therundown":
        return QuotaEstimate(
            provider, task, "datapoints", None, None, "unknown",
            "Billed datapoints depend on returned event, score, and price rows; "
            "read X-Datapoints from the response.",
        )

    if provider == "the_odds_api":
        market_count = _count_csv(markets)
        region_count = _count_csv(regions)
        if bookmakers:
            book_count = _count_csv(bookmakers)
            region_count = (book_count + 9) // 10
        if task in ("odds", "player_props"):
            upper = market_count * region_count
            if task == "player_props":
                upper *= max(0, int(events))
            return QuotaEstimate(
                provider, task, "requests", 0, upper, "upper_bound",
                "The Odds API bills one unit per unique returned market per region; "
                "empty results are free. Explicit bookmakers are grouped in tens.",
            )

    if provider == "oddize":
        if task == "odds":
            cost = 1
        elif task == "player_props":
            cost = 2 * max(0, int(prop_types))
        elif task == "alternate_lines":
            cost = 2 * max(0, int(events)) * max(0, int(alternate_types))
        elif task in ("metadata", "account_usage"):
            cost = 0
        else:
            cost = None
        if cost is not None:
            return QuotaEstimate(
                provider, task, "credits", cost, cost, "documented",
                "Oddize endpoint credit schedule; response X-Credits-Cost is authoritative.",
            )

    if provider == "oddslink":
        if task in ("metadata", "account_usage"):
            cost = 0
        elif task == "odds":
            cost = 1
        else:
            cost = None
        if cost is not None:
            return QuotaEstimate(
                provider, task, "requests", cost, cost, "documented",
                "One priced odds endpoint call per request; account usage is excluded. "
                "Prefer response x-requests-last when available.",
            )

    return QuotaEstimate(
        provider, task, "unknown", None, None, "unknown",
        "No verified cost model is available for this provider/task.",
    )



def usage_cost_total(provider: str, usage: dict | None) -> int | None:
    """Return cumulative observed cost in the provider's native quota unit."""
    usage = usage or {}
    keys = {
        "therundown": ("datapoints_cost_total", "datapoints_total"),
        "the_odds_api": ("requests_cost_total", "requests_last"),
        "oddize": ("credits_cost_total", "credits_cost"),
        "oddslink": ("requests_cost_total", "requests_last"),
    }.get(provider, ())
    for key in keys:
        value = usage.get(key)
        if value is None:
            continue
        try:
            return max(0, int(value))
        except (TypeError, ValueError, OverflowError):
            continue
    return None



def usage_cost_delta(provider: str, before: dict | None, after: dict | None) -> int | None:
    """Return a per-task cost delta only when the latest response supplied a cost header."""
    last_cost_key = {
        "therundown": "datapoints_total",
        "the_odds_api": "requests_last",
        "oddize": "credits_cost",
        "oddslink": "requests_last",
    }.get(provider)
    if not last_cost_key or (after or {}).get(last_cost_key) is None:
        return None
    after_total = usage_cost_total(provider, after)
    if after_total is None:
        return None
    before_total = usage_cost_total(provider, before)
    return max(0, after_total - (before_total or 0))
