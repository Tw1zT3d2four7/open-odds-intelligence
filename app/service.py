from datetime import datetime, timezone
import hashlib
import threading
import json
import time
from email.utils import parsedate_to_datetime
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
from . import config
from .database import OddsDatabase
from .providers.the_odds_api import TheOddsAPIProvider, ProviderError
from .providers.therundown import TheRundownProvider
from .providers.key_pool import NoAvailableKeys, ProviderKeyPool, parse_api_keys, parse_api_key_entries
from .providers.merge import merge_provider_snapshot
from .providers.oddize import OddizeProvider
from .providers.oddslink import OddsLinkProvider
from .providers.capabilities import capable_providers, provider_task_decision
from .providers.quota_costs import estimate_quota_cost, usage_cost_total, usage_cost_delta
from .providers.request_planner import RequestCandidate, plan_requests
ODDIZE_SUPPORTED_SPORTS = frozenset(OddizeProvider.SPORTS)
ODDSLINK_SUPPORTED_SPORTS = frozenset(OddsLinkProvider.SPORTS)
from .markets import analyze_markets


def _discord_event_time(value):
    """Return a Discord-rendered event time without trusting malformed provider data."""
    if not isinstance(value, str) or not value.strip():
        return "Not supplied"
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return f"<t:{int(parsed.timestamp())}:F> (<t:{int(parsed.timestamp())}:R>)"
    except (TypeError, ValueError, OverflowError, OSError):
        return "Time unavailable"


def _discord_field(name, value, inline=False):
    value = str(value) if value is not None else "—"
    return {"name": str(name)[:256], "value": value[:1024] or "—", "inline": inline}


def _discord_ev_embed(row):
    """Build a compact, scannable embed for one positive-EV market quote."""
    selection = row.get("outcome_description") or row.get("outcome") or "Selection"
    point = row.get("point")
    if point is not None:
        selection = f"{selection} ({point:+g})" if isinstance(point, (int, float)) else f"{selection} ({point})"
    fair = row.get("fair_probability")
    fair_text = f"{float(fair) * 100:.1f}%" if isinstance(fair, (int, float)) else "Unavailable"
    price = row.get("price")
    price_text = f"{price:+d}" if isinstance(price, int) and not isinstance(price, bool) else str(price or "Unavailable")
    return {
        "title": f"VALUE ALERT  •  +{float(row.get('ev_percent', 0)):.2f}% EV",
        "description": f"**{row.get('matchup') or 'Matchup unavailable'}**",
        "color": 0x2ECC71,
        "fields": [
            _discord_field("Sport / Market", f"{row.get('sport') or row.get('sport_key') or 'Sport'} · {row.get('market') or 'Market'}"),
            _discord_field("Selection", selection),
            _discord_field("Sportsbook", row.get("bookmaker") or "Unknown book", True),
            _discord_field("American odds", price_text, True),
            _discord_field("Fair probability", fair_text, True),
            _discord_field("Expected value", f"+{float(row.get('ev_percent', 0)):.2f}%", True),
            _discord_field("Consensus", f"{row.get('consensus_books', 0)} comparison books", True),
            _discord_field("Game time", _discord_event_time(row.get("commence_time"))),
        ],
        "footer": {"text": "Open Odds Intelligence · Market estimate, not a guaranteed outcome"},
    }


def _discord_arbitrage_embed(row):
    """Build a leg-by-leg arbitrage card with book, side, price and stake split."""
    fields = [
        _discord_field("Sport / Market", f"{row.get('sport') or 'Sport'} · {row.get('market') or 'Market'}"),
        _discord_field("Estimated arbitrage margin", f"{float(row.get('arb_percent', 0)):.3f}%", True),
        _discord_field("Game time", _discord_event_time(row.get("commence_time"))),
    ]
    for index, leg in enumerate(row.get("legs") or [], start=1):
        price = leg.get("price")
        price_text = f"{price:+d}" if isinstance(price, int) and not isinstance(price, bool) else str(price or "Unavailable")
        selection = leg.get("outcome") or "Selection"
        point = leg.get("point")
        if point is not None:
            selection = f"{selection} ({point:+g})" if isinstance(point, (int, float)) else f"{selection} ({point})"
        fields.append(_discord_field(
            f"LEG {index}  ·  {leg.get('bookmaker') or 'Unknown book'}",
            f"**{selection}**\nOdds: **{price_text}**  ·  Suggested stake split: **{leg.get('stake_percent', 0):.2f}%**",
        ))
    return {
        "title": f"ARBITRAGE ALERT  •  {float(row.get('arb_percent', 0)):.3f}%",
        "description": f"**{row.get('matchup') or 'Matchup unavailable'}**",
        "color": 0x3498DB,
        "fields": fields,
        "footer": {"text": "Open Odds Intelligence · Verify both prices before acting; markets can move"},
    }


class OddsService:
    def __init__(self, database=None):
        self.db = database or OddsDatabase()
        from .limits import MarketLimitsMonitor
        self.limits_monitor = MarketLimitsMonitor(path=self.db.path)
        self._refresh_lock = threading.Lock()
        self._alert_lock = threading.Lock()
        # Share one assembled snapshot across concurrent dashboard endpoints.
        self._events_cache_lock = threading.Lock()
        self._events_cache = {}
        # Snapshots change only after a provider refresh. Keep assembled reads
        # warm between refreshes and invalidate immediately after a new write.
        self._events_cache_ttl_seconds = 15.0
        self._market_analysis_cache_lock = threading.Lock()
        # Collapse simultaneous cold-cache requests into one market-analysis build.
        self._market_analysis_build_lock = threading.Lock()
        self._market_analysis_cache = {}
        self._market_analysis_cache_ttl_seconds = 15.0
        self._snapshot_generation = 0
        self._cache = {}
        self._last_error = None
        self._updated_at = None
        self._provider_usage = {}
        try:
            self._last_provider_results = json.loads(self.db.get_state("provider_coverage") or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            self._last_provider_results = {}
        def independent_account_keys(*values):
            """Keep explicit groups; otherwise isolate each credential as its own account."""
            entries = []
            for group, key in parse_api_key_entries(*values):
                if group == "default":
                    group = f"account-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]}"
                entries.append(f"{group}|{key}")
            return entries

        self._provider_key_pools = {
            "the_odds_api": ProviderKeyPool(
                "the_odds_api", independent_account_keys(
                    config.THE_ODDS_API_KEYS, config.THE_ODDS_API_KEY
                )
            ),
            "oddize": ProviderKeyPool(
                "oddize", independent_account_keys(
                    config.ODDIZE_API_KEYS, config.ODDIZE_API_KEY
                )
            ),
            "oddslink": ProviderKeyPool(
                "oddslink", independent_account_keys(
                    config.ODDSLINK_API_KEYS, config.ODDSLINK_API_KEY
                )
            ),
            "therundown": ProviderKeyPool(
                "therundown", independent_account_keys(
                    config.THERUNDOWN_API_KEYS, config.THERUNDOWN_API_KEY
                )
            ),
        }
        for provider_name, pool in self._provider_key_pools.items():
            for key_status in pool.status()["keys"]:
                saved = self.db.get_state(
                    f"provider_key_usage:{provider_name}:{key_status['key_id']}"
                )
                if saved:
                    try:
                        pool.restore_usage(
                            key_status["key_id"], json.loads(saved),
                            minimum_remaining=(
                                config.ODDS_PROVIDER_ACCOUNT_QUOTA_FLOORS.get(provider_name, {}).get(
                                    key_status.get("account_group"),
                                    config.ODDS_PROVIDER_ACCOUNT_QUOTA_FLOORS.get(provider_name, {}).get("default", {}),
                                )
                            ),
                        )
                        safe_usage = next(
                            (
                                item.get("usage", {})
                                for item in pool.status().get("keys", [])
                                if item.get("key_id") == key_status["key_id"]
                            ),
                            {},
                        )
                        self.db.set_state(
                            f"provider_key_usage:{provider_name}:{key_status['key_id']}",
                            json.dumps(safe_usage),
                        )
                    except (TypeError, ValueError, json.JSONDecodeError):
                        continue
        self._simulation_results_status = {
            "enabled": bool(config.SIMULATION_RESULTS_SYNC_ENABLED or getattr(config, "DISCORD_ALERT_RESULTS_SYNC_ENABLED", False)),
            "provider": config.ODDS_PROVIDER,
            "last_sync": self.db.get_state("simulation_results_last_sync"),
            "last_error": self.db.get_state("simulation_results_last_error"),
            "settlements_stored": len(self.db.simulation_settlements()),
            "inserted_last_run": 0, "rejected_last_run": 0,
            "reason": "Optional score synchronization is disabled." if not config.SIMULATION_RESULTS_SYNC_ENABLED else None,
        }
        saved_usage_provider = self.db.get_state("provider_usage_provider")
        saved_usage_fingerprint = self.db.get_state("provider_usage_key_fingerprint")
        configured_fingerprints = {
            hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
            for key in parse_api_keys(
                config.THERUNDOWN_API_KEYS, config.THERUNDOWN_API_KEY
            ) if config.ODDS_PROVIDER == "therundown"
        } | {
            hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
            for key in parse_api_keys(
                config.THE_ODDS_API_KEYS, config.THE_ODDS_API_KEY
            ) if config.ODDS_PROVIDER == "the_odds_api"
        } | {
            hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
            for key in parse_api_keys(config.ODDIZE_API_KEYS, config.ODDIZE_API_KEY)
            if config.ODDS_PROVIDER == "oddize"
        } | {
            hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
            for key in parse_api_keys(config.ODDSLINK_API_KEYS, config.ODDSLINK_API_KEY)
            if config.ODDS_PROVIDER == "oddslink"
        }
        if (saved_usage_provider == config.ODDS_PROVIDER and
            saved_usage_fingerprint in configured_fingerprints):
            try:
                self._provider_usage = self._safe_provider_usage(
                    json.loads(self.db.get_state("provider_usage") or "{}")
                )
                self.db.set_state("provider_usage", json.dumps(self._provider_usage))
            except (TypeError, ValueError):
                self._provider_usage = {}
        self._player_props_status = {"enabled": False, "reason": "Disabled by default."}
        stored_props_attempt = self.db.get_state("player_props_last_attempt")
        try:
            self._player_props_last_attempt = (
                datetime.fromisoformat(stored_props_attempt.replace("Z", "+00:00"))
                if stored_props_attempt else None
            )
            if (self._player_props_last_attempt is not None and
                self._player_props_last_attempt.tzinfo is None):
                self._player_props_last_attempt = self._player_props_last_attempt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            self._player_props_last_attempt = None
        if config.PLAYER_PROPS_ENABLED:
            if "the_odds_api" not in self.active_provider_names():
                self._player_props_status = {
                    "enabled": True, "sport": config.PLAYER_PROPS_SPORT,
                    "error": "Player props currently require The Odds API event-odds endpoint; TheRundown supplies main markets only.",
                }
            elif config.PLAYER_PROPS_SPORT not in config.ODDS_SPORTS:
                self._player_props_status = {
                    "enabled": True, "sport": config.PLAYER_PROPS_SPORT,
                    "error": "PLAYER_PROPS_SPORT must also be included in ODDS_SPORTS.",
                }
            else:
                remaining = 0
                if self._player_props_last_attempt is not None:
                    remaining = max(0, int(
                        config.PLAYER_PROPS_REFRESH_INTERVAL_SECONDS -
                        (datetime.now(timezone.utc) - self._player_props_last_attempt).total_seconds()
                    ))
                self._player_props_status = {
                    "enabled": True, "sport": config.PLAYER_PROPS_SPORT,
                    "markets": [m.strip() for m in config.PLAYER_PROPS_MARKETS.split(",") if m.strip()],
                    "events_requested": 0, "events_with_props": 0,
                    "reason": "Waiting for the next quota-safe player-props refresh.",
                    "next_refresh_seconds": remaining,
                    "refresh_interval_seconds": config.PLAYER_PROPS_REFRESH_INTERVAL_SECONDS,
                }
        self._alert_error = None
        self._alerts_evaluated = 0
        self._alerts_qualified = 0
        self._last_alert_check = None
        self._last_alert_evaluated = 0
        self._last_alert_qualified = 0
        self._last_alert_sent = 0
        self._last_alert_error = None

    @staticmethod
    def _safe_provider_usage(usage):
        if not isinstance(usage, dict):
            return {}
        safe = {}
        for name, value in usage.items():
            normalized = str(name).lower()
            if any(secret in normalized for secret in ("key", "token", "secret", "email", "customer", "password", "authorization", "credential", "bearer")):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                safe[str(name)] = value
        return safe

    def _record_provider_key_usage(self, provider_name, pool, lease, usage):
        provider_floors = config.ODDS_PROVIDER_ACCOUNT_QUOTA_FLOORS.get(provider_name, {})
        minimum_remaining = provider_floors.get(
            lease.account_group, provider_floors.get("default", {})
        )
        pool.record_usage(lease, usage, minimum_remaining=minimum_remaining)
        if usage:
            safe_usage = next(
                (
                    item.get("usage", {})
                    for item in pool.status().get("keys", [])
                    if item.get("key_id") == lease.fingerprint
                ),
                {},
            )
            self.db.set_state(
                f"provider_key_usage:{provider_name}:{lease.fingerprint}",
                json.dumps(safe_usage),
            )

    def _current_provider_key_fingerprint(self, provider_name=None):
        provider_name = provider_name or config.ODDS_PROVIDER
        if provider_name == "therundown":
            keys = parse_api_keys(config.THERUNDOWN_API_KEYS, config.THERUNDOWN_API_KEY)
        elif provider_name == "the_odds_api":
            keys = parse_api_keys(config.THE_ODDS_API_KEYS, config.THE_ODDS_API_KEY)
        elif provider_name == "oddize":
            keys = parse_api_keys(config.ODDIZE_API_KEYS, config.ODDIZE_API_KEY)
        elif provider_name == "oddslink":
            keys = parse_api_keys(config.ODDSLINK_API_KEYS, config.ODDSLINK_API_KEY)
        else:
            keys = []
        material = "\\0".join(keys)
        return hashlib.sha256(material.encode("utf-8")).hexdigest() if material else ""

    def _remember_provider_usage(self, usage, provider_name=None, key_fingerprint=None):
        if not usage:
            return
        provider_name = provider_name or config.ODDS_PROVIDER
        self._provider_usage = self._safe_provider_usage(usage)
        self.db.set_state("provider_usage", json.dumps(self._provider_usage))
        self.db.set_state("provider_usage_provider", provider_name)
        self.db.set_state(
            "provider_usage_key_fingerprint",
            key_fingerprint or self._current_provider_key_fingerprint(provider_name),
        )

    def _new_provider(self, provider_name, api_key):
        if provider_name == "therundown":
            return TheRundownProvider(
                api_key, utc_offset_minutes=config.RUNDOWN_UTC_OFFSET_MINUTES,
            )
        if provider_name == "the_odds_api":
            return TheOddsAPIProvider(
                api_key, config.ODDS_REGIONS, config.ODDS_MARKETS,
                config.ODDS_FORMAT, config.ODDS_BOOKMAKERS,
            )
        if provider_name == "oddize":
            return OddizeProvider(api_key)
        if provider_name == "oddslink":
            return OddsLinkProvider(api_key)
        raise ProviderError(f"Unsupported odds provider: {provider_name}")

    def _eligible_provider_account_groups(self, provider_name):
        """Return only account groups allowed to be polled under current tier controls."""
        allowed_classes = {"free"}
        if config.ODDS_PREMIUM_PROVIDER_POLLING_ENABLED:
            allowed_classes.add("premium")
        account_classes = config.ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES.get(provider_name)
        if account_classes is not None:
            pool = self._provider_key_pools.get(provider_name)
            configured_groups = {
                item["account_group"] for item in (pool.status().get("keys", []) if pool else [])
            }
            return {
                group for group, access_class in account_classes.items()
                if group in configured_groups and access_class in allowed_classes
            }
        provider_class = config.ODDS_PROVIDER_ACCESS_CLASSES.get(provider_name, "restricted")
        if provider_class not in allowed_classes:
            return set()
        pool = self._provider_key_pools.get(provider_name)
        if pool is None:
            return set()
        return {
            item["account_group"] for item in pool.status().get("keys", [])
        }

    def _fetch_provider_odds_with_rotation(self, provider_name, sport,
                                           preferred_account_groups=None):
        pool = self._provider_key_pools.get(provider_name)
        if pool is None or not pool.configured:
            raise ProviderError(f"No API keys configured for provider: {provider_name}")
        allowed_account_groups = self._eligible_provider_account_groups(provider_name)
        if preferred_account_groups is not None:
            allowed_account_groups &= set(preferred_account_groups)
        if not allowed_account_groups:
            raise ProviderError(
                f"No provider account groups are eligible for polling: {provider_name}"
            )
        last_error = None
        for _ in range(pool.status()["configured_keys"]):
            try:
                lease = pool.acquire(allowed_account_groups=allowed_account_groups)
            except NoAvailableKeys as exc:
                raise ProviderError(str(exc)) from exc
            provider = self._new_provider(provider_name, lease.key)
            try:
                events = self._fetch_odds_with_retry(provider, sport)
            except ProviderError as exc:
                # Preserve quota headers from failed keys too; they are often
                # the only authoritative signal that a free allowance is spent.
                usage = getattr(provider, "usage", {})
                self._record_provider_key_usage(provider_name, pool, lease, usage)
                self._remember_provider_usage(usage, provider_name, lease.fingerprint)
                disposition = pool.mark_failure(
                    lease,
                    status_code=getattr(exc, "status_code", None),
                    message=str(exc),
                    retry_after_seconds=getattr(exc, "retry_after", None),
                )
                last_error = exc
                if disposition in ("disabled", "cooldown"):
                    continue
                raise
            self._record_provider_key_usage(
                provider_name, pool, lease, getattr(provider, "usage", {})
            )
            pool.mark_success(lease)
            return events, provider, lease
        if last_error is not None:
            raise last_error
        raise ProviderError(f"No usable API keys remain for provider: {provider_name}")

    def active_provider_names(self):
        if getattr(config, "ODDS_PROVIDERS_EXPLICIT", False):
            # An explicit provider list is authoritative: do not silently enable
            # integrations the operator deliberately left out.
            selected = config.ODDS_PROVIDERS
        else:
            legacy = str(config.ODDS_PROVIDER or "").strip().lower()
            if legacy in self._provider_key_pools:
                selected = [legacy]
            elif legacy in {"", "none", "disabled", "off"}:
                # The default is intentionally "none", but a populated .env
                # should still work without requiring a second provider selector.
                # Discover only providers with credentials actually loaded.
                selected = [
                    name for name, pool in self._provider_key_pools.items()
                    if pool.configured
                ]
            else:
                selected = []
        return list(dict.fromkeys(
            name for name in selected if name in self._provider_key_pools
        ))

    def auto_refresh_schedule(self):
        """Provider-specific intervals that stay within the free-tier budgets."""
        configured_intervals = {
            "therundown": config.RUNDOWN_REFRESH_INTERVAL_SECONDS,
            "the_odds_api": config.ODDS_REFRESH_INTERVAL_SECONDS,
            "oddize": config.ODDIZE_REFRESH_INTERVAL_SECONDS,
            "oddslink": config.ODDSLINK_REFRESH_INTERVAL_SECONDS,
        }
        selected = set(self.active_provider_names())
        return {
            name: interval
            for name, interval in configured_intervals.items()
            if name in selected
            and interval > 0
            and self._provider_key_pools[name].configured
            and bool(self._eligible_provider_account_groups(name))
        }

    def auto_refresh_provider_names(self):
        return list(self.auto_refresh_schedule())

    @staticmethod
    def _refresh_timestamp_is_due(value, now, interval):
        if not value:
            return True
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            age = (now - parsed.astimezone(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return True
        return age >= interval

    def provider_sports_due_for_auto_refresh(self):
        """Return due (provider, sport) jobs; success is persisted per league."""
        now = datetime.now(timezone.utc)
        due = []
        for provider_name, interval in self.auto_refresh_schedule().items():
            eligible_groups = self._eligible_provider_account_groups(provider_name)
            key_states = [
                item for item in self._provider_key_pools[provider_name].status()["keys"]
                if item.get("account_group") in eligible_groups
            ]
            if not key_states or all(item["status"] != "available" for item in key_states):
                continue
            for sport_key in config.ODDS_SPORTS:
                if provider_name not in capable_providers(
                    "odds", sport_key, active_providers=[provider_name]
                ):
                    continue
                key = f"provider_auto_refresh_last:{provider_name}:{sport_key}"
                last = self.db.get_state(key)
                # Honor the pre-upgrade provider-wide timestamp until each
                # league has its own successful refresh record.
                if last is None:
                    last = self.db.get_state(f"provider_auto_refresh_last:{provider_name}")
                if self._refresh_timestamp_is_due(last, now, interval):
                    due.append((provider_name, sport_key))
        return due

    def providers_due_for_auto_refresh(self):
        """Compatibility view for callers that only need provider names."""
        return list(dict.fromkeys(
            provider for provider, _sport in self.provider_sports_due_for_auto_refresh()
        ))

    def mark_auto_refresh(self, providers, sport=None):
        stamp = datetime.now(timezone.utc).isoformat()
        for provider_name in providers:
            key = f"provider_auto_refresh_last:{provider_name}"
            if sport:
                key += f":{sport}"
            self.db.set_state(key, stamp)
        return stamp

    @property
    def configured(self):
        return any(
            self._provider_key_pools[name].configured
            for name in self.active_provider_names()
        )

    def _provider_key_status_with_access(self):
        """Expose both raw key health and whether tier policy permits polling it."""
        result = {}
        for provider_name, pool in self._provider_key_pools.items():
            pool_status = pool.status()
            account_overrides = config.ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES.get(provider_name)
            provider_class = config.ODDS_PROVIDER_ACCESS_CLASSES.get(provider_name, "restricted")
            for key_status in pool_status.get("keys", []):
                group = key_status.get("account_group")
                access_class = (
                    account_overrides.get(group)
                    if account_overrides is not None
                    else provider_class
                )
                eligible = (
                    access_class == "free"
                    or (
                        access_class == "premium"
                        and config.ODDS_PREMIUM_PROVIDER_POLLING_ENABLED
                    )
                )
                key_status["access_class"] = access_class or "unclassified"
                key_status["eligible_for_polling"] = bool(eligible)
                if eligible:
                    key_status["polling_reason"] = "Eligible under current provider access policy."
                elif access_class == "premium":
                    key_status["polling_reason"] = "Premium account polling is disabled."
                elif access_class is None:
                    key_status["polling_reason"] = (
                        "Account group is not classified in ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES."
                    )
                else:
                    key_status["polling_reason"] = (
                        "Provider account class is restricted from polling."
                    )
            result[provider_name] = pool_status
        return result

    def status(self):
        stored = self.db.snapshot_status()
        now = datetime.now(timezone.utc)
        latest_by_sport = {item["sport"]: item for item in stored.get("sports", [])}
        sport_freshness = []
        for sport in config.ODDS_SPORTS:
            snapshot = latest_by_sport.get(sport)
            if snapshot is None:
                sport_freshness.append({
                    "sport": sport, "last_updated": None, "age_seconds": None,
                    "event_count": 0, "freshness": "unavailable",
                })
                continue
            try:
                fetched = datetime.fromisoformat(str(snapshot["fetched_at"]).replace("Z", "+00:00"))
                if fetched.tzinfo is None:
                    fetched = fetched.replace(tzinfo=timezone.utc)
                age = max(0, int((now - fetched.astimezone(timezone.utc)).total_seconds()))
                freshness = "stale" if age > config.ODDS_DATA_STALE_AFTER_SECONDS else "current"
            except (TypeError, ValueError):
                age, freshness = None, "unknown"
            sport_freshness.append({
                "sport": sport, "last_updated": snapshot["fetched_at"],
                "age_seconds": age, "event_count": snapshot["event_count"],
                "freshness": freshness,
            })
        states = {item["freshness"] for item in sport_freshness}
        if not states:
            data_freshness = "unavailable"
        elif "stale" in states:
            data_freshness = "stale"
        elif "unavailable" in states or "unknown" in states:
            data_freshness = "partial"
        else:
            data_freshness = "current"
        alert_status = self.db.alert_status()
        return {"provider": config.ODDS_PROVIDER,
                "provider_access_classes": dict(config.ODDS_PROVIDER_ACCESS_CLASSES),
                "provider_account_access_classes": {
                    provider: dict(groups)
                    for provider, groups in config.ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES.items()
                },
                "provider_account_quota_floors": {
                    provider: {
                        group: dict(metrics)
                        for group, metrics in groups.items()
                    }
                    for provider, groups in config.ODDS_PROVIDER_ACCOUNT_QUOTA_FLOORS.items()
                },
                "premium_provider_polling_enabled": config.ODDS_PREMIUM_PROVIDER_POLLING_ENABLED,
                "providers": self.active_provider_names(),
                "auto_refresh_providers": self.auto_refresh_provider_names(),
                "configured": self.configured,
                "last_updated": self._updated_at or stored.get("last_updated"),
                "provider_work_in_progress": self._refresh_lock.locked(),
                "last_error": self._last_error, "sports": config.ODDS_SPORTS,
                "odds_regions": config.ODDS_REGIONS,
                "odds_bookmakers": config.ODDS_BOOKMAKERS,
                "live_data_available": bool(stored.get("events")) or bool(self._cache),
                "data_freshness": data_freshness,
                "data_stale_after_seconds": config.ODDS_DATA_STALE_AFTER_SECONDS,
                "sport_freshness": sport_freshness,
                "stored_snapshots": stored["snapshots"], "stored_events": stored["events"],
                "stored_bookmakers": stored.get("bookmakers", 0),
                "provider_usage": self._provider_usage,
                "provider_usage_provider": self.db.get_state("provider_usage_provider"),
                "provider_usage_key_id": self.db.get_state("provider_usage_key_fingerprint"),
                "provider_coverage": self._last_provider_results,
                "provider_keys": self._provider_key_status_with_access(),
                "simulation_results": self._simulation_results_status,
                "player_props": self._player_props_status,
                "auto_refresh_schedule": self.auto_refresh_schedule(),
                "refresh_interval_seconds": min(self.auto_refresh_schedule().values())
                if self.auto_refresh_schedule() else 0,
                "alert_refresh_interval_seconds": config.DISCORD_ALERT_REFRESH_INTERVAL_SECONDS if config.DISCORD_WEBHOOK_URL else 0,
                "alerts_evaluated": self._alerts_evaluated,
                "alerts_qualified": self._alerts_qualified,
                "last_alert_check": self._last_alert_check,
                "last_alert_evaluated": self._last_alert_evaluated,
                "last_alert_qualified": self._last_alert_qualified,
                "last_alert_sent": self._last_alert_sent,
                "last_alert_error": self._last_alert_error,
                "alerts_enabled": bool(config.DISCORD_WEBHOOK_URL),
                "alerts_sent": alert_status["sent"],
                "last_alert_at": alert_status["last_sent"],
                "alert_error": self._alert_error}

    def refresh(self, sport=None, providers=None):
        # Prevent manual clicks and the background scheduler from overlapping
        # provider requests and consuming duplicate quota.
        if not self._refresh_lock.acquire(blocking=False):
            return {"ok": False, "skipped": True, "in_progress": True,
                    "error": "Another provider task is already running; this request was not started to protect provider quota.",
                    "events": 0}
        try:
            return self._refresh_locked(sport, providers)
        finally:
            self._refresh_lock.release()

    @staticmethod
    def _retry_delay(error, attempt):
        """Return a bounded delay, honoring Retry-After without trusting unbounded input."""
        base = min(
            config.PROVIDER_RETRY_BASE_DELAY_SECONDS * (2 ** attempt),
            config.PROVIDER_RETRY_MAX_DELAY_SECONDS,
        )
        raw = getattr(error, "retry_after", None)
        if raw:
            try:
                requested = float(raw)
            except (TypeError, ValueError):
                try:
                    retry_at = parsedate_to_datetime(str(raw))
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    requested = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    requested = base
            # Never retry earlier than the provider requested. If its delay
            # exceeds our bounded in-refresh wait budget, defer to a later
            # operator/scheduler refresh instead of violating Retry-After.
            if requested > config.PROVIDER_RETRY_MAX_DELAY_SECONDS:
                return None
            return max(0.0, requested)
        return base

    def _provider_task_due(self, provider_name, task_name, sport, interval_seconds):
        """Throttle optional provider endpoints independently from main odds."""
        state_key = f"provider_task_last_attempt:{provider_name}:{task_name}:{sport}"
        last = self.db.get_state(state_key)
        now = datetime.now(timezone.utc)
        if not self._refresh_timestamp_is_due(last, now, interval_seconds):
            return False
        # Persist before the call: manual refreshes and retries must not turn
        # a failing optional endpoint into a quota-consuming request loop.
        self.db.set_state(state_key, now.isoformat())
        return True

    def _fetch_odds_with_retry(self, provider, sport):
        """Retry only transient failures; never repeat quota or credential failures."""
        attempts = config.PROVIDER_RETRY_ATTEMPTS
        for attempt in range(attempts + 1):
            try:
                return provider.fetch_odds(sport)
            except ProviderError as exc:
                # A 429 means the provider has explicitly denied quota/rate
                # capacity. Do not issue another request during this refresh.
                if (attempt >= attempts or not getattr(exc, "retryable", False)
                        or getattr(exc, "status_code", None) == 429):
                    raise
                delay = self._retry_delay(exc, attempt)
                if delay is None:
                    raise
                time.sleep(delay)

    def _refresh_locked(self, sport=None, providers=None):
        provider_names = self.active_provider_names()
        provider_names = [
            name for name in provider_names
            if self._eligible_provider_account_groups(name)
        ]
        if providers is not None:
            requested_providers = set(providers)
            provider_names = [name for name in provider_names if name in requested_providers]
        configured_names = [
            name for name in provider_names if self._provider_key_pools[name].configured
        ]
        if not configured_names:
            self._last_error = "No configured API keys for the selected odds providers."
            return {"ok": False, "error": self._last_error, "events": 0}
        sports = [sport] if sport else config.ODDS_SPORTS
        count = 0
        successful_sports = 0
        provider_errors = []
        provider_results_summary = {}
        for sport_key in sports:
            source_results = []
            source_usages = {}
            source_coverage = {}
            successful_providers = []
            successful_provider_account_groups = {}
            skipped_providers = []
            skipped_unconfigured = []
            props_candidates = []
            if config.ODDIZE_PROPS_ENABLED and "oddize" in provider_names:
                props_candidates.append("oddize")
            if (config.PLAYER_PROPS_ENABLED
                    and sport_key == config.PLAYER_PROPS_SPORT
                    and "the_odds_api" in provider_names):
                props_candidates.append("the_odds_api")
            def available_account_groups_for_task(task, active):
                candidates = capable_providers(
                    task, sport_key, active_providers=active
                )
                result = {}
                for candidate in candidates:
                    candidate_pool = self._provider_key_pools.get(candidate)
                    eligible_groups = self._eligible_provider_account_groups(candidate)
                    if not candidate_pool:
                        continue
                    groups = sorted({
                        item.get("account_group")
                        for item in candidate_pool.status().get("keys", [])
                        if item.get("status") == "available"
                        and item.get("account_group") in eligible_groups
                    })
                    if groups:
                        result[candidate] = groups
                return result

            props_account_groups = available_account_groups_for_task(
                "player_props", props_candidates
            )
            props_available = list(props_account_groups)
            props_decision = provider_task_decision(
                "player_props", sport_key,
                active_providers=props_candidates,
                available_providers=props_available,
                available_account_groups=props_account_groups,
            )
            # Compare candidates using the fraction of each account's own
            # remaining allowance, never raw credits vs requests. Unknown
            # balances/costs are held rather than guessed.
            props_plan_candidates = []
            props_max_events = config.PLAYER_PROPS_MAX_EVENTS
            props_market_count = len([
                item for item in config.PLAYER_PROPS_MARKETS.split(",")
                if item.strip()
            ])
            for candidate_priority, candidate_provider in enumerate(props_candidates):
                candidate_pool = self._provider_key_pools.get(candidate_provider)
                if candidate_pool is None:
                    continue
                if candidate_provider == "oddize":
                    quota_unit = "credits"
                    remaining_field = "credits_remaining"
                    estimate = estimate_quota_cost(
                        candidate_provider, "player_props",
                        prop_types=config.ODDIZE_PROP_TYPES_PER_REFRESH,
                    )
                    estimated_cost = estimate.maximum
                    coverage_units = min(props_max_events, 10) * config.ODDIZE_PROP_TYPES_PER_REFRESH
                elif candidate_provider == "the_odds_api":
                    quota_unit = "requests"
                    remaining_field = "requests_remaining"
                    estimate = estimate_quota_cost(
                        candidate_provider, "player_props",
                        markets=config.PLAYER_PROPS_MARKETS,
                        regions=config.ODDS_REGIONS,
                        bookmakers=config.ODDS_BOOKMAKERS,
                        events=config.PLAYER_PROPS_MAX_EVENTS,
                    )
                    estimated_cost = estimate.maximum
                    coverage_units = props_market_count * config.PLAYER_PROPS_MAX_EVENTS
                else:
                    continue
                key_rows = [
                    row for row in candidate_pool.status().get("keys", [])
                    if row.get("status") == "available"
                    and row.get("account_group") in props_account_groups.get(candidate_provider, [])
                ]
                by_group = {}
                for row in key_rows:
                    by_group.setdefault(row["account_group"], []).append(row)
                for account_group, group_rows in by_group.items():
                    observed = [
                        row.get("usage", {}).get(remaining_field)
                        for row in group_rows
                    ]
                    # A group may contain multiple credentials sharing one
                    # allowance. Use the most conservative observed balance.
                    if not observed or any(value is None for value in observed):
                        remaining = None
                    else:
                        try:
                            remaining = min(int(value) for value in observed)
                        except (TypeError, ValueError, OverflowError):
                            remaining = None
                    floors = config.ODDS_PROVIDER_ACCOUNT_QUOTA_FLOORS.get(
                        candidate_provider, {}
                    )
                    floor = floors.get(account_group, floors.get("default", {}))
                    reserve = int(floor.get(remaining_field, 0) or 0)
                    props_plan_candidates.append(RequestCandidate(
                        provider=candidate_provider,
                        quota_unit=quota_unit,
                        estimated_cost=estimated_cost,
                        remaining=remaining,
                        reserve=reserve,
                        marginal_coverage=coverage_units,
                        priority=candidate_priority,
                        account_group=account_group,
                    ))
            props_plan = plan_requests(
                "player_props", sport_key, props_plan_candidates
            )
            planned = props_plan["selected"][0] if props_plan["selected"] else None
            props_provider = planned["provider"] if planned else None
            props_account_group = planned["account_group"] if planned else None
            props_decision["selected"] = props_provider
            props_decision["planner"] = props_plan
            if planned:
                props_decision["reason"] = planned["reason"]
            else:
                props_decision["reason"] = props_plan["reason"]
            odds_candidates = capable_providers(
                "odds", sport_key, active_providers=provider_names
            )
            odds_account_groups = available_account_groups_for_task("odds", provider_names)
            odds_available = list(odds_account_groups)
            odds_decision = {
                "task": "odds",
                "sport": sport_key,
                "candidates": odds_candidates,
                "available": odds_available,
                "available_account_groups": odds_account_groups,
                "selected": odds_available,
                "reason": (
                    "Query each eligible, available odds source once because sources add "
                    "complementary sportsbook coverage; merge observations with provenance."
                    if odds_available else
                    "No eligible odds source currently has an available account."
                ),
            }
            alt_active = provider_names if config.ODDIZE_ALTS_ENABLED else []
            alt_decision = provider_task_decision(
                "alternate_lines", sport_key,
                active_providers=alt_active,
                available_providers=list(available_account_groups_for_task("alternate_lines", alt_active)),
                available_account_groups=available_account_groups_for_task("alternate_lines", alt_active),
            )
            score_decision = provider_task_decision(
                "scores", sport_key,
                active_providers=provider_names,
                available_providers=list(available_account_groups_for_task("scores", provider_names)),
                available_account_groups=available_account_groups_for_task("scores", provider_names),
            )
            limits_decision = provider_task_decision(
                "posted_market_limits", sport_key,
                active_providers=provider_names,
                available_providers=list(available_account_groups_for_task("posted_market_limits", provider_names)),
                available_account_groups=available_account_groups_for_task("posted_market_limits", provider_names),
            )
            provider_decisions = {
                "odds": odds_decision,
                "player_props": props_decision,
                "alternate_lines": alt_decision,
                "scores": score_decision,
                "posted_market_limits": limits_decision,
            }
            task_quota_usage = {}

            def record_task_quota(provider_name, task_name, before_usage, provider, **estimate_args):
                actual_cost = usage_cost_delta(
                    provider_name, before_usage, getattr(provider, "usage", {}) or {}
                )
                estimate = estimate_quota_cost(
                    provider_name, task_name,
                    observed_cost=actual_cost,
                    **estimate_args,
                )
                return {
                    "unit": estimate.unit,
                    "estimated_minimum": estimate.minimum,
                    "estimated_maximum": estimate.maximum,
                    "actual_cost": actual_cost,
                    "confidence": estimate.confidence,
                    "basis": estimate.basis,
                }

            for provider_name in provider_names:
                if provider_name not in capable_providers(
                    "odds", sport_key, active_providers=[provider_name]
                ):
                    skipped_providers.append(provider_name)
                    continue
                pool = self._provider_key_pools.get(provider_name)
                if pool is None or not pool.configured:
                    skipped_unconfigured.append(provider_name)
                    continue
                try:
                    preferred_groups = (
                        {props_account_group}
                        if provider_name == props_provider and props_account_group
                        else None
                    )
                    events, provider, lease = self._fetch_provider_odds_with_rotation(
                        provider_name, sport_key,
                        preferred_account_groups=preferred_groups,
                    )
                    source_usages[provider_name] = dict(getattr(provider, "usage", {}) or {})
                    self._remember_provider_usage(
                        provider.usage, provider_name, lease.fingerprint
                    )
                    oddize_quota_blocked = False
                    oddize_props = None
                    oddize_alts = None
                    if (events and provider_name == props_provider == "oddize" and config.ODDIZE_PROPS_ENABLED
                            and provider_name in capable_providers(
                                "player_props", sport_key, active_providers=[provider_name]
                            ) and self._provider_task_due(
                                provider_name, "player_props", sport_key,
                                config.ODDIZE_PROPS_REFRESH_INTERVAL_SECONDS,
                            )):
                        cursor_key = f"oddize_prop_cursor:{sport_key}"
                        try:
                            prop_cursor = int(self.db.get_state(cursor_key) or 0)
                        except (TypeError, ValueError):
                            prop_cursor = 0
                        props_usage_before = dict(provider.usage)
                        try:
                            oddize_props = provider.fetch_props(
                                sport_key, events,
                                max_prop_types=config.ODDIZE_PROP_TYPES_PER_REFRESH,
                                cursor=prop_cursor,
                            )
                            self.db.set_state(
                                cursor_key, str(oddize_props.get("next_cursor", 0))
                            )
                            self._record_provider_key_usage(
                                provider_name, pool, lease, provider.usage
                            )
                            self._remember_provider_usage(
                                provider.usage, provider_name, lease.fingerprint
                            )
                        except ProviderError as props_error:
                            self._record_provider_key_usage(
                                provider_name, pool, lease, provider.usage
                            )
                            pool.mark_failure(
                                lease,
                                status_code=getattr(props_error, "status_code", None),
                                message=str(props_error),
                                retry_after_seconds=getattr(props_error, "retry_after", None),
                            )
                            oddize_quota_blocked = getattr(props_error, "status_code", None) in (402, 429)
                            provider_errors.append(
                                f"{sport_key} / {provider_name} props: {props_error}"
                            )
                            oddize_props = {
                                "prop_types_requested": [], "props_added": 0,
                                "reason": str(props_error),
                            }
                        if oddize_props and oddize_props.get("prop_types_requested"):
                            task_quota_usage.setdefault(provider_name, {})["player_props"] = (
                                record_task_quota(
                                    provider_name, "player_props", props_usage_before, provider,
                                    prop_types=len(oddize_props.get("prop_types_requested") or []),
                                )
                            )
                    if (events and provider_name == "oddize" and config.ODDIZE_ALTS_ENABLED
                            and not oddize_quota_blocked
                            and provider_name in capable_providers(
                                "alternate_lines", sport_key, active_providers=[provider_name]
                            )):
                        alt_event_count = min(
                            len(events), config.ODDIZE_ALT_EVENTS_PER_REFRESH
                        )
                        alt_estimate = estimate_quota_cost(
                            provider_name, "alternate_lines",
                            events=alt_event_count, alternate_types=2,
                        )
                        alt_floors = config.ODDS_PROVIDER_ACCOUNT_QUOTA_FLOORS.get(
                            provider_name, {}
                        )
                        alt_floor = alt_floors.get(
                            lease.account_group, alt_floors.get("default", {})
                        )
                        try:
                            alt_remaining = (
                                int(provider.usage.get("credits_remaining"))
                                if provider.usage.get("credits_remaining") is not None
                                else None
                            )
                        except (TypeError, ValueError, OverflowError):
                            alt_remaining = None
                        alt_plan = plan_requests(
                            "alternate_lines", sport_key, [RequestCandidate(
                                provider=provider_name,
                                quota_unit="credits",
                                estimated_cost=alt_estimate.maximum,
                                remaining=alt_remaining,
                                reserve=int(alt_floor.get("credits_remaining", 0) or 0),
                                marginal_coverage=alt_event_count * 2,
                                priority=0,
                                account_group=lease.account_group,
                            )],
                        )
                        alt_decision["planner"] = alt_plan
                        if alt_plan["selected"] and self._provider_task_due(
                            provider_name, "alternate_lines", sport_key,
                            config.ODDIZE_ALTS_REFRESH_INTERVAL_SECONDS,
                        ):
                            alt_usage_before = dict(provider.usage)
                            try:
                                oddize_alts = provider.fetch_alternate_lines(
                                    sport_key, events,
                                    max_events=config.ODDIZE_ALT_EVENTS_PER_REFRESH,
                                )
                                self._record_provider_key_usage(
                                    provider_name, pool, lease, provider.usage
                                )
                                self._remember_provider_usage(
                                    provider.usage, provider_name, lease.fingerprint
                                )
                            except ProviderError as alt_error:
                                self._record_provider_key_usage(
                                    provider_name, pool, lease, provider.usage
                                )
                                pool.mark_failure(
                                    lease,
                                    status_code=getattr(alt_error, "status_code", None),
                                    message=str(alt_error),
                                    retry_after_seconds=getattr(alt_error, "retry_after", None),
                                )
                                provider_errors.append(
                                    f"{sport_key} / {provider_name} alternate lines: {alt_error}"
                                )
                            if oddize_alts and oddize_alts.get("events_requested"):
                                task_quota_usage.setdefault(provider_name, {})["alternate_lines"] = (
                                    record_task_quota(
                                        provider_name, "alternate_lines", alt_usage_before, provider,
                                        events=int(oddize_alts.get("events_requested") or 0),
                                        alternate_types=2,
                                    )
                                )
                        elif not alt_plan["selected"]:
                            alt_decision["reason"] = alt_plan["reason"]
                    if (events and config.PLAYER_PROPS_ENABLED
                            and sport_key == config.PLAYER_PROPS_SPORT
                            and provider_name == props_provider == "the_odds_api"
                            and provider_name in capable_providers(
                                "player_props", sport_key, active_providers=[provider_name]
                            )):
                        now = datetime.now(timezone.utc)
                        due = (
                            self._player_props_last_attempt is None
                            or (now - self._player_props_last_attempt).total_seconds()
                            >= config.PLAYER_PROPS_REFRESH_INTERVAL_SECONDS
                        )
                        if due:
                            self._player_props_last_attempt = now
                            self.db.set_state("player_props_last_attempt", now.isoformat())
                            props_usage_before = dict(provider.usage)
                            try:
                                self._player_props_status = provider.fetch_player_props(
                                    sport_key, events, config.PLAYER_PROPS_MARKETS,
                                    config.PLAYER_PROPS_MAX_EVENTS,
                                )
                                self._player_props_status["last_updated"] = now.isoformat()
                                self._player_props_status["refresh_interval_seconds"] = (
                                    config.PLAYER_PROPS_REFRESH_INTERVAL_SECONDS
                                )
                            except ProviderError as props_error:
                                self._player_props_status = {
                                    "enabled": True, "sport": sport_key,
                                    "events_requested": 0, "events_with_props": 0,
                                    "reason": str(props_error),
                                    "last_attempt": now.isoformat(),
                                    "refresh_interval_seconds": config.PLAYER_PROPS_REFRESH_INTERVAL_SECONDS,
                                }
                                provider_errors.append(
                                    f"{sport_key} / {provider_name} props: {props_error}"
                                )
                                pool.mark_failure(
                                    lease,
                                    status_code=getattr(props_error, "status_code", None),
                                    message=str(props_error),
                                    retry_after_seconds=getattr(props_error, "retry_after", None),
                                )
                            finally:
                                self._record_provider_key_usage(
                                    provider_name, pool, lease, provider.usage
                                )
                                self._remember_provider_usage(
                                    provider.usage, provider_name, lease.fingerprint
                                )
                            props_requests = int(
                                (self._player_props_status or {}).get("events_requested") or 0
                            )
                            if props_requests > 0:
                                task_quota_usage.setdefault(provider_name, {})["player_props"] = (
                                    record_task_quota(
                                        provider_name, "player_props", props_usage_before, provider,
                                        markets=config.PLAYER_PROPS_MARKETS,
                                        regions=config.ODDS_REGIONS,
                                        bookmakers=config.ODDS_BOOKMAKERS,
                                        events=props_requests,
                                    )
                                )
                        else:
                            remaining = max(
                                0, int(
                                    config.PLAYER_PROPS_REFRESH_INTERVAL_SECONDS
                                    - (now - self._player_props_last_attempt).total_seconds()
                                )
                            )
                            self._player_props_status = {
                                "enabled": True, "sport": sport_key,
                                "events_requested": 0, "events_with_props": 0,
                                "reason": "Waiting for the quota-safe player-props refresh interval.",
                                "next_refresh_seconds": remaining,
                                "refresh_interval_seconds": config.PLAYER_PROPS_REFRESH_INTERVAL_SECONDS,
                            }
                    # Keep the baseline odds response usage for odds coverage and limits;\n                    # optional props/alts calls update the key ledger separately.\n                    source_usages.setdefault(provider_name, dict(getattr(provider, "usage", {}) or {}))
                    books_seen, markets_seen = set(), set()
                    quote_count = prop_quote_count = 0
                    for source_event in events:
                        for source_book in source_event.get("bookmakers") or []:
                            books_seen.add(source_book.get("key"))
                            for source_market in source_book.get("markets") or []:
                                market_key = str(source_market.get("key") or "")
                                markets_seen.add(market_key)
                                outcomes = source_market.get("outcomes") or []
                                quote_count += len(outcomes)
                                if "player" in market_key.lower() or "prop" in market_key.lower():
                                    prop_quote_count += len(outcomes)
                    source_coverage[provider_name] = {
                        "events": len(events),
                        "books": sorted(book for book in books_seen if book),
                        "book_count": len([book for book in books_seen if book]),
                        "markets": sorted(markets_seen),
                        "market_count": len(markets_seen),
                        "quotes": quote_count,
                        "prop_quotes": prop_quote_count,
                    }
                    usage = source_usages[provider_name]
                    actual_cost = usage_cost_total(provider_name, usage)
                    estimate = estimate_quota_cost(
                        provider_name, "odds",
                        markets=config.ODDS_MARKETS,
                        regions=config.ODDS_REGIONS,
                        bookmakers=config.ODDS_BOOKMAKERS,
                        observed_cost=actual_cost,
                    )
                    source_coverage[provider_name]["quota"] = {
                        "unit": estimate.unit,
                        "estimated_minimum": estimate.minimum,
                        "estimated_maximum": estimate.maximum,
                        "confidence": estimate.confidence,
                        "actual_cost": estimate.minimum if estimate.confidence == "observed" else None,
                        "basis": estimate.basis,
                    }
                    # Preserve the non-secret account group on every quote so
                    # mixed free/premium credentials under one provider stay isolated.
                    for source_event in events or []:
                        for source_book in source_event.get("bookmakers") or []:
                            for source_market in source_book.get("markets") or []:
                                for source_outcome in source_market.get("outcomes") or []:
                                    if isinstance(source_outcome, dict):
                                        source_outcome["source_account_group"] = lease.account_group
                                        account_classes = config.ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES.get(provider_name)
                                        source_class = (
                                            account_classes.get(lease.account_group, "restricted")
                                            if account_classes is not None
                                            else config.ODDS_PROVIDER_ACCESS_CLASSES.get(provider_name, "restricted")
                                        )
                                        source_outcome["source_access_class"] = (
                                            source_class if source_class in {"free", "premium"} else "restricted"
                                        )
                                        if "size" in source_outcome:
                                            size_provider = str(
                                                source_outcome.get("size_source_provider") or provider_name
                                            )
                                            if size_provider == provider_name:
                                                source_outcome["size_source_provider"] = provider_name
                                                source_outcome["size_source_account_group"] = lease.account_group
                                                source_outcome["size_source_access_class"] = source_outcome["source_access_class"]
                    source_results.append((provider_name, events))
                    successful_providers.append(provider_name)
                    successful_provider_account_groups[provider_name] = {lease.account_group}
                    if provider_name == "oddize":
                        provider_results_summary.setdefault(sport_key, {}).update({
                            "oddize_props": oddize_props,
                            "oddize_alternate_lines": oddize_alts,
                        })
                except ProviderError as exc:
                    provider_errors.append(f"{sport_key} / {provider_name}: {exc}")
                    continue

            if not source_results:
                provider_results_summary[sport_key] = {
                    "providers_succeeded": [],
                    "provider_decisions": provider_decisions,
                    "provider_errors": list(provider_errors),
                    "task_quota_usage": task_quota_usage,
                    "events": 0,
                }
                continue

            # Merge this provider refresh with the latest quotes from providers
            # that were not refreshed. A single-provider poll must not replace
            # the other providers' still-current sportsbook data.
            existing_events = self.db.latest_events(sport=sport_key)
            events, snapshot_providers = merge_provider_snapshot(
                existing_events, successful_providers, source_results,
                provider_access_classes=config.ODDS_PROVIDER_ACCESS_CLASSES,
                provider_account_access_classes=config.ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES,
                refreshed_provider_account_groups=successful_provider_account_groups,
            )
            fetched_at = datetime.now(timezone.utc).isoformat()
            snapshot_provider = "+".join(snapshot_providers)
            self.db.save_snapshot(sport_key, events, snapshot_provider, fetched_at)
            self._invalidate_events_cache()
            self._cache[sport_key] = events
            if "oddslink" in successful_providers:
                oddslink_events = next(
                    (items for name, items in source_results if name == "oddslink"), []
                )
                try:
                    from .limits import oddslink_keyset_fingerprint
                    self.limits_monitor.ingest_events(
                        oddslink_events,
                        observed_at=fetched_at,
                        usage=source_usages.get("oddslink"),
                        key_fingerprint=oddslink_keyset_fingerprint(),
                        source_provider="oddslink",
                        source_access_class=config.ODDS_PROVIDER_ACCESS_CLASSES.get("oddslink", "restricted"),
                        source_capability="posted_market_limits",
                    )
                except Exception as limits_error:
                    provider_results_summary.setdefault(sport_key, {})[
                        "limits_ingest_warning"
                    ] = str(limits_error)
            # Keep CLV calculations inside one access tier. Premium consensus
            # must never borrow free quotes (or vice versa), and the database
            # stores the same exact selection separately for each tier.
            free_clv_events = self.events(
                sport_key, include_premium=False, preserve_account_groups=True
            )
            free_clv_candidates = analyze_markets(
                free_clv_events, min_ev=config.CLV_MIN_EV_PERCENT,
                min_consensus_books=2, best_only=False,
            )["opportunities"]
            free_clv_candidates = [
                row for row in free_clv_candidates
                if row.get("source_access_class") == "free"
            ]
            self.db.record_clv_candidates(free_clv_candidates, fetched_at)

            premium_clv_events = self.events(
                sport_key, include_premium=True, preserve_account_groups=True
            )
            premium_only_events = []
            for source_event in premium_clv_events:
                premium_event = dict(source_event)
                premium_books = []
                for source_book in source_event.get("bookmakers") or []:
                    premium_book = dict(source_book)
                    premium_markets = []
                    for source_market in source_book.get("markets") or []:
                        premium_market = dict(source_market)
                        premium_market["outcomes"] = [
                            outcome for outcome in source_market.get("outcomes") or []
                            if outcome.get("source_access_class") == "premium"
                        ]
                        if premium_market["outcomes"]:
                            premium_markets.append(premium_market)
                    if premium_markets:
                        premium_book["markets"] = premium_markets
                        premium_books.append(premium_book)
                premium_event["bookmakers"] = premium_books
                if premium_books:
                    premium_only_events.append(premium_event)
            premium_clv_candidates = analyze_markets(
                premium_only_events, min_ev=config.CLV_MIN_EV_PERCENT,
                min_consensus_books=2, best_only=False,
            )["opportunities"]
            premium_clv_candidates = [
                row for row in premium_clv_candidates
                if row.get("source_access_class") == "premium"
            ]
            self.db.record_clv_candidates(premium_clv_candidates, fetched_at)
            count += len(events)
            successful_sports += 1
            # Report coverage from the complete merged snapshot, not only
            # the providers contacted during this particular refresh.
            snapshot_coverage = {}
            for provider_name in snapshot_providers:
                covered_events = set()
                books_seen, markets_seen = set(), set()
                quote_count = prop_quote_count = 0
                for merged_event in events:
                    for merged_book in merged_event.get("bookmakers") or []:
                        for merged_market in merged_book.get("markets") or []:
                            market_key = str(merged_market.get("key") or "")
                            for outcome in merged_market.get("outcomes") or []:
                                if outcome.get("source_provider") != provider_name:
                                    continue
                                covered_events.add(merged_event.get("id"))
                                books_seen.add(merged_book.get("key"))
                                markets_seen.add(market_key)
                                quote_count += 1
                                if "player" in market_key.lower() or "prop" in market_key.lower():
                                    prop_quote_count += 1
                snapshot_coverage[provider_name] = {
                    "events": len(covered_events),
                    "books": sorted(book for book in books_seen if book),
                    "book_count": len(books_seen),
                    "markets": sorted(markets_seen),
                    "market_count": len(markets_seen),
                    "quotes": quote_count,
                    "prop_quotes": prop_quote_count,
                }
                if provider_name in source_coverage:
                    snapshot_coverage[provider_name]["quota"] = source_coverage[provider_name].get("quota", {})
            provider_results_summary[sport_key] = {
                **provider_results_summary.get(sport_key, {}),
                "providers_succeeded": successful_providers,
                "providers_in_snapshot": snapshot_providers,
                "providers_skipped_for_league_coverage": skipped_providers,
                "providers_skipped_unconfigured": skipped_unconfigured,
                "provider_coverage": snapshot_coverage,
                "provider_decisions": provider_decisions,
                "task_quota_usage": task_quota_usage,
                "events": len(events),
            }

        # A failed poll must never advance the last-successful-refresh timestamp.
        if successful_sports:
            self._updated_at = datetime.now(timezone.utc).isoformat()
        if provider_results_summary:
            self._last_provider_results.update(provider_results_summary)
            self.db.set_state("provider_coverage", json.dumps(self._last_provider_results))
        complete = successful_sports == len(sports)
        self._last_error = (
            "; ".join(provider_errors)[:2000] if provider_errors
            else None if successful_sports
            else "No provider returned odds for any requested sport."
        )
        alerts_sent = self._dispatch_alerts() if successful_sports else 0
        alert_status = self.status()
        return {
            "ok": complete and successful_sports > 0,
            "partial": bool(provider_errors) or not complete,
            "events": count,
            "sports_refreshed": successful_sports,
            "sports_requested": len(sports),
            "provider_results": provider_results_summary,
            "provider_errors": provider_errors,
            "error": "; ".join(provider_errors)[:2000] if provider_errors else None,
            "updated_at": self._updated_at,
            "alerts_sent": alerts_sent,
            "alerts_enabled": alert_status["alerts_enabled"],
            "alerts_evaluated": alert_status["last_alert_evaluated"],
            "alerts_qualified": alert_status["last_alert_qualified"],
            "alert_error": alert_status["last_alert_error"],
        }


    def discord_results_sync_enabled(self):
        """Enable score-only final-result sync when Discord lifecycle needs it."""
        pool = self._provider_key_pools.get("therundown")
        return bool(
            getattr(config, "DISCORD_ALERT_RESULTS_SYNC_ENABLED", False)
            and config.DISCORD_WEBHOOK_URL
            and "therundown" in capable_providers(
                "scores", active_providers=self.active_provider_names()
            )
            and pool is not None and pool.configured
            and bool(self._eligible_provider_account_groups("therundown"))
        )

    def sync_simulation_results(self):
        """Collect verified final scores for archived games using the configured key pool."""
        discord_enabled = self.discord_results_sync_enabled()
        eligible_account_groups = self._eligible_provider_account_groups("therundown")
        simulator_enabled = bool(
            config.SIMULATION_RESULTS_SYNC_ENABLED
            and "therundown" in capable_providers(
                "scores", active_providers=self.active_provider_names()
            )
            and self._provider_key_pools["therundown"].configured
            and eligible_account_groups
        )
        if not (discord_enabled or simulator_enabled):
            self._simulation_results_status.update({
                "enabled": False,
                "reason": "Final-score sync is disabled, or TheRundown is not active with a configured key.",
            })
            return {"ok": False, "skipped": True, "reason": "disabled"}
        if not self._refresh_lock.acquire(blocking=False):
            return {"ok": False, "skipped": True,
                    "reason": "Odds refresh is active; score sync deferred to protect provider rate limits."}

        pool = self._provider_key_pools["therundown"]
        now = datetime.now(timezone.utc)
        inserted = corrected = duplicates = rejected = groups_checked = events_returned = 0
        errors = []
        try:
            groups = self.db.pending_simulation_result_dates(
                [sport for sport in config.ODDS_SPORTS if sport in TheRundownProvider.SPORTS],
                lookback_days=config.SIMULATION_RESULTS_LOOKBACK_DAYS, now=now,
                offset_minutes=config.RUNDOWN_UTC_OFFSET_MINUTES,
                recheck_days=config.SIMULATION_RESULTS_RECHECK_DAYS,
            )
            due_groups = []
            for group in groups:
                state_key = "simulation_results_attempt:{}:{}".format(group["sport"], group["event_date"])
                previous = self.db.get_state(state_key)
                try:
                    previous_at = datetime.fromisoformat(previous.replace("Z", "+00:00")) if previous else None
                    if previous_at is not None and previous_at.tzinfo is None:
                        previous_at = previous_at.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    previous_at = None
                if previous_at is None or (now - previous_at.astimezone(timezone.utc)).total_seconds() >= config.SIMULATION_RESULTS_RETRY_SECONDS:
                    due_groups.append((group, state_key))

            due_groups = due_groups[:config.SIMULATION_RESULTS_MAX_GROUPS_PER_RUN]
            for group, state_key in due_groups:
                self.db.set_state(state_key, datetime.now(timezone.utc).isoformat())
                group_done = False
                last_error = None
                for _ in range(pool.status()["configured_keys"] + 1):
                    try:
                        lease = pool.acquire(allowed_account_groups=eligible_account_groups)
                    except NoAvailableKeys as exc:
                        last_error = ProviderError(str(exc))
                        break
                    provider = self._new_provider("therundown", lease.key)
                    try:
                        results = provider.fetch_scores(group["sport"], [group["event_date"]])
                    except ProviderError as exc:
                        usage = getattr(provider, "usage", {})
                        self._record_provider_key_usage("therundown", pool, lease, usage)
                        self._remember_provider_usage(usage, "therundown", lease.fingerprint)
                        disposition = pool.mark_failure(
                            lease, status_code=getattr(exc, "status_code", None),
                            message=str(exc), retry_after_seconds=getattr(exc, "retry_after", None),
                        )
                        last_error = exc
                        if disposition in ("disabled", "cooldown"):
                            continue
                        break
                    usage = getattr(provider, "usage", {})
                    self._record_provider_key_usage("therundown", pool, lease, usage)
                    self._remember_provider_usage(usage, "therundown", lease.fingerprint)
                    pool.mark_success(lease)
                    events_returned += len(results)
                    saved = self.db.save_simulation_settlements(results)
                    inserted += saved["inserted"]
                    corrected += saved.get("corrected", 0)
                    duplicates += saved["duplicates"]
                    rejected += len(saved["rejected"])
                    groups_checked += 1
                    group_done = True
                    break
                if not group_done and last_error is not None:
                    errors.append(str(group["sport"]) + " " + str(group["event_date"]) + ": " + str(last_error))

            last_sync = datetime.now(timezone.utc).isoformat()
            last_error_text = "; ".join(errors)[:1000] if errors else None
            self.db.set_state("simulation_results_last_sync", last_sync)
            self.db.set_state("simulation_results_last_error", last_error_text or "")
            self._simulation_results_status = {
                "enabled": True, "provider": "therundown", "last_sync": last_sync,
                "last_error": last_error_text, "groups_pending": len(groups),
                "groups_checked": groups_checked, "events_returned": events_returned,
                "inserted_last_run": inserted, "corrected_last_run": corrected,
                "duplicates_last_run": duplicates, "rejected_last_run": rejected,
                "settlements_stored": len(self.db.simulation_settlements()),
                "lookback_days": config.SIMULATION_RESULTS_LOOKBACK_DAYS,
                "recheck_days": config.SIMULATION_RESULTS_RECHECK_DAYS,
                "refresh_interval_seconds": config.SIMULATION_RESULTS_SYNC_INTERVAL_SECONDS,
                "retry_interval_seconds": config.SIMULATION_RESULTS_RETRY_SECONDS,
                "max_groups_per_run": config.SIMULATION_RESULTS_MAX_GROUPS_PER_RUN,
                "discord_lifecycle_sync": discord_enabled,
                "data_policy": "Score-only affiliate_ids=0 requests; only verified final scores for event IDs already in local odds snapshots are stored.",
            }
            # Newly stored final scores are reflected by the normal Discord alert
            # lifecycle checker, which edits the original webhook message in place.
            self._update_discord_alert_lifecycle()
            return {"ok": not bool(errors), "groups_checked": groups_checked,
                    "events_returned": events_returned, "inserted": inserted,
                    "corrected": corrected, "duplicates": duplicates,
                    "rejected": rejected, "error": last_error_text}
        finally:
            self._refresh_lock.release()

    def evaluate_alerts(self):
        """Evaluate current stored odds snapshots without refreshing a provider."""
        if not config.DISCORD_WEBHOOK_URL:
            return 0
        return self._dispatch_alerts()

    def _update_discord_alert_lifecycle(self):
        """Edit previously delivered webhook messages when a game starts or is verified final."""
        if not config.DISCORD_WEBHOOK_URL:
            return []
        errors = []
        now = datetime.now(timezone.utc)
        webhook_base = config.DISCORD_WEBHOOK_URL.split("?", 1)[0].rstrip("/")
        for alert in self.db.pending_alert_lifecycle():
            try:
                commence = datetime.fromisoformat(
                    str(alert.get("commence_time") or "").replace("Z", "+00:00")
                )
                if commence.tzinfo is None:
                    continue
                is_final = self.db.has_final_settlement(alert["event_id"])
                is_started = now >= commence.astimezone(timezone.utc)
                if is_final:
                    next_status = "final"
                    status_title = "FINAL — GAME COMPLETED"
                    color = 0x7F8C8D
                elif is_started and alert["lifecycle_status"] == "pregame":
                    next_status = "started"
                    status_title = "GAME STARTED — NO LONGER A PRE-GAME OPPORTUNITY"
                    color = 0xE67E22
                else:
                    continue

                embed = json.loads(alert.get("embed_json") or "{}")
                if not isinstance(embed, dict):
                    continue
                original_title = str(embed.get("title") or "OPEN ODDS INTELLIGENCE ALERT")
                embed["title"] = f"{status_title} · {original_title}"[:256]
                embed["color"] = color
                fields = embed.setdefault("fields", [])
                fields.append(_discord_field(
                    "Alert status", status_title
                ))
                updated_at = int(now.timestamp())
                fields.append(_discord_field(
                    "Status updated", f"<t:{updated_at}:F> (<t:{updated_at}:R>)"
                ))
                payload = json.dumps({
                    "embeds": [embed],
                    "allowed_mentions": {"parse": []},
                }).encode()
                request = Request(
                    f"{webhook_base}/messages/{alert['message_id']}",
                    data=payload,
                    headers={"Content-Type": "application/json",
                             "User-Agent": "OpenOddsIntelligence/0.4"},
                    method="PATCH",
                )
                with urlopen(request, timeout=8) as response:
                    if response.status not in (200, 204):
                        raise RuntimeError(
                            f"Discord message edit returned HTTP {response.status}"
                        )
                self.db.update_alert_lifecycle(alert["fingerprint"], next_status)
            except HTTPError as exc:
                errors.append(
                    f"Discord lifecycle edit HTTP {exc.code} for event "
                    f"{alert.get('event_id', 'unknown')}: {str(exc)[:160]}"
                )
            except Exception as exc:
                errors.append(
                    f"Discord lifecycle edit for event "
                    f"{alert.get('event_id', 'unknown')}: {str(exc)[:160]}"
                )
        return errors

    def _dispatch_alerts(self):
        """Serialize alert checks so scheduled and post-refresh checks cannot overlap."""
        if not self._alert_lock.acquire(blocking=False):
            return 0
        try:
            return self._dispatch_alerts_locked()
        finally:
            self._alert_lock.release()

    def _dispatch_alerts_locked(self):
        """Select the strongest alerts from one upcoming calendar-day slate."""
        self._last_alert_check = datetime.now(timezone.utc).isoformat()
        self._last_alert_evaluated = 0
        self._last_alert_qualified = 0
        self._last_alert_sent = 0
        self._last_alert_error = None
        if not config.DISCORD_WEBHOOK_URL:
            return 0

        errors = self._update_discord_alert_lifecycle()
        sent = 0
        delivery_limit = config.DISCORD_ALERT_MAX_PER_CYCLE
        rate_limited = False
        # Global Discord delivery is not subscriber-scoped in identity mode;
        # keep it on the public/free dataset while preserving legacy operator behavior.
        events = (
            self.events(include_premium=False)
            if config.AUTH_MODE == "identity" else self.events()
        )
        events_by_id = {
            str(event.get("id")): event for event in events
            if isinstance(event, dict) and event.get("id") is not None
        }
        now = datetime.now(timezone.utc)

        def event_datetime(event):
            value = event.get("commence_time")
            if not isinstance(value, str) or not value.strip():
                return None
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.astimezone(timezone.utc)
            except (TypeError, ValueError, OverflowError):
                return None

        # A Discord cycle represents one slate only: the nearest upcoming
        # game date, based on the provider's event commence timestamp.
        upcoming = [
            parsed for event in events
            if isinstance(event, dict)
            for parsed in [event_datetime(event)]
            if parsed is not None and parsed >= now
        ]
        if not upcoming:
            return 0
        slate_date = min(upcoming).date()

        candidates = []
        for event in events:
            if not isinstance(event, dict):
                continue
            commence = event_datetime(event)
            if commence is None or commence.date() != slate_date or commence < now:
                continue
            try:
                result = analyze_markets(
                    [event], min_ev=config.ALERT_MIN_EV_PERCENT,
                    min_consensus_books=2,
                )
            except Exception as exc:
                errors.append(f"Analysis for {event.get('id', 'unknown event')}: {exc}")
                continue

            self._last_alert_evaluated += len(result["opportunities"]) + len(result["arbitrage"])
            for row in result["opportunities"]:
                if row["ev_percent"] < config.ALERT_MIN_EV_PERCENT:
                    continue
                identity = ["ev", row["event_id"], row["market"], row["outcome"],
                            row.get("outcome_description"), row.get("point"),
                            row["bookmaker_key"], int(round(row["price"] / 5.0)),
                            int(round(row["ev_percent"] / 2.0))]
                summary = (
                    f'VALUE +{row["ev_percent"]:.2f}% · {row["matchup"]} · '
                    f'{row["market"]} · {row["outcome"]} · {row["bookmaker"]} '
                    f'({row["price"]:+d})'
                )
                # Edge is the primary rank; independent-book support breaks ties.
                rank = (float(row["ev_percent"]), int(row.get("consensus_books") or 0))
                candidates.append((rank, "ev", identity, summary, _discord_ev_embed(row)))
            for row in result["arbitrage"]:
                if row["arb_percent"] < config.ALERT_MIN_ARB_PERCENT:
                    continue
                identity = ["arb", row["event_id"], row["market"], row.get("line"),
                            int(round(row["arb_percent"] / 0.5)),
                            sorted((leg["bookmaker_key"], leg["outcome"],
                                    int(round(leg["price"] / 5.0)))
                                   for leg in row["legs"])]
                summary = (
                    f'ARBITRAGE {row["arb_percent"]:.3f}% · {row["matchup"]} · '
                    f'{row["market"]}'
                )
                rank = (float(row["arb_percent"]), len({leg["bookmaker_key"] for leg in row["legs"]}))
                candidates.append((rank, "arbitrage", identity, summary, _discord_arbitrage_embed(row)))

        self._last_alert_qualified = len(candidates)
        # Sort the entire slate before delivery; never let event iteration order
        # decide which opportunities make the three-alert cut.
        candidates.sort(key=lambda item: (item[0][0], item[0][1]), reverse=True)

        for _rank, alert_type, identity, message, embed in candidates:
            if sent >= delivery_limit:
                break
            fingerprint = hashlib.sha256(
                json.dumps(identity, sort_keys=True).encode()
            ).hexdigest()
            try:
                event_id = str(identity[1])
                event = events_by_id.get(event_id, {})
                commence_time = event.get("commence_time")
                if not self.db.claim_alert(
                    fingerprint, alert_type, message,
                    event_id=event_id, commence_time=commence_time,
                ):
                    continue
                generated_at = int(datetime.now(timezone.utc).timestamp())
                embed.setdefault("fields", []).append(_discord_field(
                    "Alert timestamp", f"<t:{generated_at}:F> (<t:{generated_at}:R>)"
                ))
                embed_json = json.dumps(embed, sort_keys=True)
                # Discord returns the created message ID only with wait=true.
                separator = "&" if "?" in config.DISCORD_WEBHOOK_URL else "?"
                post_url = f"{config.DISCORD_WEBHOOK_URL}{separator}wait=true"
                payload = json.dumps({"embeds": [embed], "allowed_mentions": {"parse": []}}).encode()
                request = Request(
                    post_url, data=payload,
                    headers={"Content-Type": "application/json",
                             "User-Agent": "OpenOddsIntelligence/0.4"},
                    method="POST",
                )
                with urlopen(request, timeout=8) as response:
                    if response.status not in (200, 204):
                        raise RuntimeError(
                            f"Discord webhook returned HTTP {response.status}"
                        )
                    response_reader = getattr(response, "read", None)
                    response_body = response_reader() if callable(response_reader) else b""
                if response_body:
                    try:
                        discord_message = json.loads(response_body.decode("utf-8"))
                        message_id = discord_message.get("id") if isinstance(discord_message, dict) else None
                        if message_id:
                            self.db.mark_alert_message(fingerprint, message_id, embed_json)
                    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
                        pass
                sent += 1
                if sent < delivery_limit:
                    time.sleep(0.5)
            except HTTPError as exc:
                self.db.release_alert(fingerprint)
                if exc.code == 429:
                    retry_after = (exc.headers.get("Retry-After")
                                   if exc.headers else None)
                    suffix = f"; retry after {retry_after}s" if retry_after else ""
                    errors.append(f"Discord rate limit reached (HTTP 429){suffix}; remaining alerts deferred to the next check.")
                    rate_limited = True
                    break
                errors.append(f"Discord webhook HTTP {exc.code}: {str(exc)[:200]}")
            except Exception as exc:
                self.db.release_alert(fingerprint)
                errors.append(str(exc)[:300])

        self._last_alert_sent = sent
        self._alerts_evaluated += self._last_alert_evaluated
        self._alerts_qualified += self._last_alert_qualified
        self._last_alert_error = "; ".join(errors)[:1000] if errors else None
        self._alert_error = self._last_alert_error
        return sent

    def _invalidate_events_cache(self):
        with self._events_cache_lock:
            self._events_cache.clear()
        with self._market_analysis_cache_lock:
            self._snapshot_generation += 1
            self._market_analysis_cache.clear()

    def cached_market_analysis(self, cache_key, builder):
        """Reuse expensive market calculations and collapse concurrent cold misses."""
        with self._market_analysis_cache_lock:
            generation = self._snapshot_generation
            key = (generation, *tuple(cache_key))
            cached = self._market_analysis_cache.get(key)
            if cached and time.monotonic() - cached[0] < self._market_analysis_cache_ttl_seconds:
                return cached[1]

        # Several dashboard endpoints can request the same analysis together on
        # first load. Without single-flight coordination, every request repeats
        # the full calculation and competes for CPU. Recheck after acquiring the
        # build lock so only the first request performs the work.
        with self._market_analysis_build_lock:
            with self._market_analysis_cache_lock:
                generation = self._snapshot_generation
                key = (generation, *tuple(cache_key))
                cached = self._market_analysis_cache.get(key)
                if cached and time.monotonic() - cached[0] < self._market_analysis_cache_ttl_seconds:
                    return cached[1]
            result = builder()
            with self._market_analysis_cache_lock:
                if generation == self._snapshot_generation:
                    self._market_analysis_cache[key] = (time.monotonic(), result)
            return result

    def events(self, sport=None, limit=None, offset=0, include_premium=None, preserve_account_groups=False):
        """Return a short-lived shared snapshot for concurrent dashboard reads."""
        scope_key = "all" if include_premium is None else ("paid" if include_premium else "free")
        cache_key = (sport or "__all__") + f":{limit}:{offset}:scope={scope_key}:groups={int(bool(preserve_account_groups))}"
        now = time.monotonic()
        cached = self._events_cache.get(cache_key)
        if cached and now - cached[0] < self._events_cache_ttl_seconds:
            return cached[1]
        with self._events_cache_lock:
            now = time.monotonic()
            cached = self._events_cache.get(cache_key)
            if cached and now - cached[0] < self._events_cache_ttl_seconds:
                return cached[1]
            access_classes = (
                ("free",) if include_premium is False
                else ("free", "premium") if include_premium is True
                else None
            )
            stored = self.db.latest_events(
                sport,
                limit=None if include_premium is not None else limit,
                offset=0 if include_premium is not None else offset,
                access_classes=access_classes,
            )
            if stored:
                result = stored
            elif sport:
                result = list(self._cache.get(sport, []))
                if limit is not None and include_premium is None:
                    result = result[offset:offset + limit]
            else:
                result = [event for group in self._cache.values() for event in group]
                if limit is not None and include_premium is None:
                    result = result[offset:offset + limit]
            scoped = []
            for event in result:
                event_copy = dict(event)
                books = []
                for book in event.get("bookmakers") or []:
                    book_copy = dict(book)
                    markets = []
                    for market in book.get("markets") or []:
                        market_copy = dict(market)
                        outcome_map = {}
                        for raw_outcome in market.get("outcomes") or []:
                            if not (
                                include_premium is None
                                or raw_outcome.get("source_access_class") == "free"
                                or (include_premium and raw_outcome.get("source_access_class") == "premium")
                            ):
                                continue
                            outcome = dict(raw_outcome)
                            size_class = outcome.get("size_source_access_class")
                            if include_premium is not None and not (
                                size_class == "free"
                                or (include_premium and size_class == "premium")
                            ):
                                outcome.pop("size", None)
                                outcome.pop("size_source_provider", None)
                                outcome.pop("size_source_access_class", None)
                            identity = (
                                outcome.get("name"),
                                outcome.get("description") or outcome.get("participant") or "",
                                outcome.get("point"),
                            )
                            if preserve_account_groups:
                                identity += (
                                    outcome.get("source_provider") or "",
                                    outcome.get("source_account_group") or "",
                                    outcome.get("source_access_class") or "restricted",
                                )
                            updated = str(outcome.get("updated_at") or outcome.get("source_updated_at") or "")
                            score = (updated, 1 if outcome.get("source_access_class") == "premium" else 0)
                            previous = outcome_map.get(identity)
                            if previous is None or score > previous[0]:
                                outcome_map[identity] = (score, outcome)
                        outcomes = [item[1] for item in outcome_map.values()]
                        if outcomes:
                            market_copy["outcomes"] = outcomes
                            markets.append(market_copy)
                    if markets:
                        book_copy["markets"] = markets
                        books.append(book_copy)
                if books:
                    visible_sources = sorted({
                        str(outcome.get("source_provider"))
                        for book in books
                        for market in book.get("markets") or []
                        for outcome in market.get("outcomes") or []
                        if outcome.get("source_provider")
                    })
                    event_copy["bookmakers"] = books
                    event_copy["sources"] = visible_sources
                    event_copy["source"] = "+".join(visible_sources) if visible_sources else "stored"
                    scoped.append(event_copy)
            if limit is not None and include_premium is not None:
                scoped = scoped[offset:offset + limit]
            self._events_cache[cache_key] = (time.monotonic(), scoped)
            return scoped

    def history(self, event_id, market_key, outcome_name, bookmaker_key=None, point=None,
                limit=100, outcome_description=None, include_premium=None):
        return self.db.history(event_id, market_key, outcome_name, bookmaker_key, point,
                               limit, outcome_description, include_premium)

    def clv_report(self, sport=None, limit=500, include_premium=None):
        return self.db.clv_report(sport, limit, include_premium)

    def movement(self, sport=None, limit=200, include_premium=None):
        return self.db.movement(sport, limit, include_premium)

    def movement_history(self, event_id, market_key, outcome_name,
                         bookmaker_key, limit=500, outcome_description=None, include_premium=None):
        return self.db.movement_history(
            event_id, market_key, outcome_name, bookmaker_key, limit, outcome_description,
            include_premium
        )


service = OddsService()
