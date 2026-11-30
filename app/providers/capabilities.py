"""Declarative provider capability registry used by the orchestration layer.

Capabilities describe implemented adapter operations, not commercial plan limits.
Quota costs are deliberately not guessed here; those belong to provider/account
usage metadata and must be observed from authoritative response headers.
"""
from dataclasses import dataclass
from typing import FrozenSet

from .therundown import TheRundownProvider
from .oddize import OddizeProvider
from .oddslink import OddsLinkProvider


@dataclass(frozen=True)
class ProviderCapability:
    tasks: FrozenSet[str]
    sports: FrozenSet[str] | None = None
    markets: FrozenSet[str] | None = None

    def supports(self, task: str, sport: str | None = None,
                 market: str | None = None) -> bool:
        if task not in self.tasks:
            return False
        if sport and self.sports is not None and sport not in self.sports:
            return False
        if market and self.markets is not None and market not in self.markets:
            return False
        return True


_MAIN_MARKETS = frozenset({"h2h", "spreads", "totals"})
PROVIDER_CAPABILITIES = {
    "therundown": ProviderCapability(
        tasks=frozenset({"odds", "scores"}),
        sports=frozenset(TheRundownProvider.SPORTS),
        markets=_MAIN_MARKETS,
    ),
    # The Odds API accepts provider-native sport keys, so the adapter does not
    # maintain a static league allowlist. Its props operation is separate.
    "the_odds_api": ProviderCapability(
        tasks=frozenset({"odds", "player_props"}),
        sports=None,
    ),
    "oddize": ProviderCapability(
        tasks=frozenset({"odds", "player_props", "alternate_lines"}),
        sports=frozenset(OddizeProvider.SPORTS),
        markets=_MAIN_MARKETS,
    ),
    "oddslink": ProviderCapability(
        tasks=frozenset({"odds", "posted_market_limits"}),
        sports=frozenset(OddsLinkProvider.SPORTS),
    ),
}


def capable_providers(task: str, sport: str | None = None,
                      market: str | None = None,
                      active_providers=None) -> list[str]:
    """Return capable active providers in operator-configured priority order."""
    selected = list(active_providers or PROVIDER_CAPABILITIES)
    return [
        name for name in dict.fromkeys(selected)
        if PROVIDER_CAPABILITIES.get(name)
        and PROVIDER_CAPABILITIES[name].supports(task, sport, market)
    ]


_TASK_PREFERENCE = {
    # Oddize batches player props by sport/market; The Odds API fetches props
    # event-by-event, so prefer the batched adapter and retain a fallback.
    "player_props": ("oddize", "the_odds_api"),
    "scores": ("therundown",),
    "posted_market_limits": ("oddslink",),
    "alternate_lines": ("oddize",),
}


def select_preferred_provider(task: str, sport: str | None = None,
                              active_providers=None, available_providers=None) -> str | None:
    """Choose the most request-efficient capable provider for a single task."""
    active = list(active_providers or PROVIDER_CAPABILITIES)
    available = set(available_providers if available_providers is not None else active)
    candidates = capable_providers(task, sport, active_providers=active)
    candidates = [name for name in candidates if name in available]
    preference = _TASK_PREFERENCE.get(task, ())
    candidates.sort(key=lambda name: (
        preference.index(name) if name in preference else len(preference),
        name,
    ))
    return candidates[0] if candidates else None
