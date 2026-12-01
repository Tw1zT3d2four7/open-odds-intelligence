from app.providers.key_pool import NoAvailableKeys, ProviderKeyPool


def test_grouped_provider_keys_keep_account_groups_and_share_quota():
    pool = ProviderKeyPool(
        "example",
        ["primary|AbC-Key,primary|Def-Key\nsecondary|GhI-Key"],
    )

    first = pool.acquire()
    second = pool.acquire()
    third = pool.acquire()

    assert [first.account_group, second.account_group, third.account_group] == [
        "primary", "primary", "secondary"
    ]
    assert [first.key, second.key, third.key] == ["AbC-Key", "Def-Key", "GhI-Key"]

    assert pool.mark_failure(first, status_code=429, message="quota exceeded") == "cooldown"
    assert pool.status()["keys"][0]["status"] == "quota_cooldown"
    assert pool.status()["keys"][1]["status"] == "quota_cooldown"
    assert pool.status()["keys"][2]["status"] == "available"


def test_ungrouped_provider_keys_keep_legacy_shared_default_group():
    pool = ProviderKeyPool("example", ["One-Key,Two-Key"])
    assert {item["account_group"] for item in pool.status()["keys"]} == {"default"}



def test_account_group_polling_filter_never_leases_premium_or_unknown_groups():
    pool = ProviderKeyPool(
        "example",
        ["free-account|Free-Key,premium-account|Premium-Key,unknown|Other-Key"],
    )

    first = pool.acquire(allowed_account_groups={"free-account"})
    second = pool.acquire(allowed_account_groups={"free-account"})
    assert first.account_group == second.account_group == "free-account"
    assert first.key == second.key == "Free-Key"
    assert {item["account_group"]: item["status"] for item in pool.status()["keys"]} == {
        "free-account": "available",
        "premium-account": "available",
        "unknown": "available",
    }

    try:
        pool.acquire(allowed_account_groups={"not-configured"})
    except NoAvailableKeys:
        pass
    else:
        raise AssertionError("An ineligible account group must never be leased")



def test_score_sync_cannot_poll_premium_only_account_when_premium_polling_is_off(tmp_path, monkeypatch):
    from app import config
    from app.database import OddsDatabase
    from app.service import OddsService

    service = OddsService(database=OddsDatabase(tmp_path / "odds.sqlite3"))
    service._provider_key_pools["therundown"] = ProviderKeyPool(
        "therundown", ["premium-account|PremiumCaseKey"]
    )
    monkeypatch.setattr(
        config, "ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES",
        {"therundown": {"premium-account": "premium"}},
    )
    monkeypatch.setattr(config, "ODDS_PREMIUM_PROVIDER_POLLING_ENABLED", False)
    monkeypatch.setattr(config, "SIMULATION_RESULTS_SYNC_ENABLED", True)
    monkeypatch.setattr(service, "active_provider_names", lambda: ["therundown"])

    result = service.sync_simulation_results()

    assert result["skipped"] is True
    assert result["reason"] == "disabled"



def test_account_access_class_configuration_parses_comma_and_newline_entries(monkeypatch):
    import importlib
    from app import config

    with monkeypatch.context() as scoped:
        scoped.setenv(
            "ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES",
            "The_Odds_API|FREE=free\nThe_Odds_API|Pro=premium",
        )
        scoped.setenv(
            "ODDS_PROVIDER_ACCOUNT_QUOTA_FLOORS",
            "The_Odds_API|FREE=credits_remaining:250\nThe_Odds_API|Pro=datapoints_remaining:1000",
        )
        importlib.reload(config)
        assert config.ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES == {
            "the_odds_api": {"free": "free", "pro": "premium"}
        }
        assert config.ODDS_PROVIDER_ACCOUNT_QUOTA_FLOORS == {
            "the_odds_api": {
                "free": {"credits_remaining": 250},
                "pro": {"datapoints_remaining": 1000},
            }
        }

    # Restore module-level config values to match the restored process environment.
    importlib.reload(config)



def test_account_group_status_aggregates_quota_without_exposing_credentials():
    pool = ProviderKeyPool(
        "example",
        ["free-account|FirstCaseKey,free-account|SecondCaseKey"],
    )
    lease = pool.acquire()
    pool.record_usage(lease, {
        "credits_remaining": 42,
        "period_resets_at": "2026-12-01T00:00:00Z",
        "api_key": "NeverExposeThisValue",
    })

    status = pool.status()
    assert len(status["account_groups"]) == 1
    group = status["account_groups"][0]
    assert group["account_group"] == "free-account"
    assert group["configured_keys"] == 2
    assert group["available_keys"] == 2
    assert group["usage"]["credits_remaining"] == 42
    assert "api_key" not in group["usage"]
    assert "NeverExposeThisValue" not in repr(status)



def test_service_never_persists_raw_provider_credentials_from_usage_payload(tmp_path):
    from app.database import OddsDatabase
    from app.service import OddsService

    database = OddsDatabase(tmp_path / "usage-sanitization.sqlite3")
    service = OddsService(database=database)
    pool = ProviderKeyPool("example", ["free-account|CaseSensitiveKey"])
    lease = pool.acquire()
    usage = {
        "credits_remaining": 17,
        "usage_observed_at": "2026-11-26T00:00:00Z",
        "api_key": "NeverPersistThisKey",
        "access_token": "NeverPersistThisToken",
        "authorization": "Bearer NeverPersistThisAuthorization",
        "password": "NeverPersistThisPassword",
    }

    service._record_provider_key_usage("example", pool, lease, usage)
    service._remember_provider_usage(usage, "example", lease.fingerprint)

    per_key = database.get_state(f"provider_key_usage:example:{lease.fingerprint}")
    latest = database.get_state("provider_usage")
    assert "NeverPersistThisKey" not in per_key
    assert "NeverPersistThisToken" not in per_key
    assert "NeverPersistThisKey" not in latest
    assert "NeverPersistThisToken" not in latest
    assert "NeverPersistThisAuthorization" not in latest
    assert "NeverPersistThisPassword" not in latest
    assert "credits_remaining" in latest



def test_quota_reserve_floor_pauses_entire_account_group_after_success():
    pool = ProviderKeyPool(
        "example",
        ["free-account|FreeKeyOne,free-account|FreeKeyTwo,premium-account|PremiumKey"],
    )
    lease = pool.acquire(allowed_account_groups={"free-account", "premium-account"})
    pool.record_usage(
        lease,
        {"credits_remaining": 80, "period_resets_at": "2026-12-01T00:00:00Z"},
        minimum_remaining={"credits_remaining": 100},
    )
    # A successful HTTP response must not clear the reserve-floor cooldown.
    pool.mark_success(lease)

    status = pool.status()
    by_group = {item["account_group"]: item for item in status["account_groups"]}
    assert by_group["free-account"]["available_keys"] == 0
    assert by_group["free-account"]["quota_cooldown_keys"] == 2
    assert by_group["free-account"]["usage"]["quota_floor_triggered"] == "credits_remaining"
    assert by_group["free-account"]["usage"]["quota_floor_threshold"] == 100
    assert by_group["premium-account"]["available_keys"] == 1



def test_service_startup_scrubs_legacy_provider_usage_secrets(tmp_path, monkeypatch):
    import hashlib
    import json
    from app import config
    from app.database import OddsDatabase
    from app.service import OddsService

    key = "CaseSensitiveLegacyKey"
    key_id = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    monkeypatch.setattr(config, "ODDS_PROVIDER", "the_odds_api")
    monkeypatch.setattr(config, "THE_ODDS_API_KEY", key)
    monkeypatch.setattr(config, "THE_ODDS_API_KEYS", "")
    monkeypatch.setattr(
        config, "ODDS_PROVIDER_ACCOUNT_QUOTA_FLOORS",
        {"the_odds_api": {"default": {"credits_remaining": 100}}},
    )
    database = OddsDatabase(tmp_path / "legacy-usage.sqlite3")
    database.set_state("provider_usage_provider", "the_odds_api")
    database.set_state("provider_usage_key_fingerprint", key_id)
    database.set_state("provider_usage", json.dumps({
        "credits_remaining": 9, "api_key": "LegacyGlobalSecret",
    }))
    database.set_state(
        f"provider_key_usage:the_odds_api:{key_id}",
        json.dumps({
            "credits_remaining": 8,
            "period_resets_at": "2026-12-01T00:00:00Z",
            "access_token": "LegacyPerKeySecret",
        }),
    )

    service = OddsService(database=database)

    assert "LegacyGlobalSecret" not in database.get_state("provider_usage")
    assert "LegacyPerKeySecret" not in database.get_state(
        f"provider_key_usage:the_odds_api:{key_id}"
    )
    assert "credits_remaining" in service._provider_usage
    assert service._provider_key_pools["the_odds_api"].status()["keys"][0]["status"] == "quota_cooldown"


def test_scheduler_ignores_available_but_ineligible_premium_keys(tmp_path, monkeypatch):
    from app import config
    from app.database import OddsDatabase
    from app.service import OddsService

    monkeypatch.setattr(config, "ODDS_PROVIDER", "therundown")
    monkeypatch.setattr(config, "ODDS_PROVIDERS_EXPLICIT", True, raising=False)
    monkeypatch.setattr(config, "ODDS_PROVIDERS", ["therundown"], raising=False)
    monkeypatch.setattr(
        config, "THERUNDOWN_API_KEYS",
        "free-account|FreeKey,premium-account|PremiumKey",
    )
    monkeypatch.setattr(config, "THERUNDOWN_API_KEY", "")
    monkeypatch.setattr(
        config, "ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES",
        {"therundown": {"free-account": "free", "premium-account": "premium"}},
    )
    monkeypatch.setattr(config, "ODDS_PREMIUM_PROVIDER_POLLING_ENABLED", False)
    monkeypatch.setattr(config, "RUNDOWN_REFRESH_INTERVAL_SECONDS", 3600)

    service = OddsService(OddsDatabase(tmp_path / "eligible-scheduler-accounts.sqlite3"))
    pool = service._provider_key_pools["therundown"]
    free_lease = pool.acquire(allowed_account_groups={"free-account"})
    pool.mark_failure(free_lease, status_code=429, retry_after_seconds=3600)

    assert pool.status()["keys"][1]["status"] == "available"
    assert service.provider_sports_due_for_auto_refresh() == []



def test_service_treats_each_ungrouped_api_key_as_an_independent_account(
    tmp_path, monkeypatch
):
    from app import config
    from app.database import OddsDatabase
    from app.service import OddsService

    for name, value in {
        "THERUNDOWN_API_KEYS": "Rundown-One,Rundown-Two",
        "THERUNDOWN_API_KEY": "",
        "THE_ODDS_API_KEYS": "Odds-One,Odds-Two",
        "THE_ODDS_API_KEY": "",
        "ODDIZE_API_KEYS": "Oddize-One,Oddize-Two",
        "ODDIZE_API_KEY": "",
        "ODDSLINK_API_KEYS": "OddsLink-One,OddsLink-Two",
        "ODDSLINK_API_KEY": "",
    }.items():
        monkeypatch.setattr(config, name, value, raising=False)

    service = OddsService(OddsDatabase(tmp_path / "independent-provider-accounts.sqlite3"))

    for provider_name in ("therundown", "the_odds_api", "oddize", "oddslink"):
        groups = {
            item["account_group"]
            for item in service._provider_key_pools[provider_name].status()["keys"]
        }
        assert len(groups) == 2, provider_name
        assert all(group.startswith("account-") for group in groups), provider_name



def test_service_status_identifies_the_account_behind_latest_quota_meter(tmp_path):
    from app.database import OddsDatabase
    from app.service import OddsService

    database = OddsDatabase(tmp_path / "quota-source-status.sqlite3")
    service = OddsService(database=database)
    database.set_state("provider_usage_provider", "therundown")
    database.set_state("provider_usage_key_fingerprint", "a1b2c3d4e5f6")

    status = service.status()

    assert status["provider_usage_provider"] == "therundown"
    assert status["provider_usage_key_id"] == "a1b2c3d4e5f6"



def test_provider_key_status_distinguishes_available_from_eligible(tmp_path, monkeypatch):
    from app import config
    from app.database import OddsDatabase
    from app.service import OddsService

    monkeypatch.setattr(config, "THERUNDOWN_API_KEYS",
                        "free-account|FreeKey,premium-account|PremiumKey,unknown-account|UnknownKey")
    monkeypatch.setattr(config, "THERUNDOWN_API_KEY", "")
    monkeypatch.setattr(config, "ODDS_PROVIDER_ACCOUNT_ACCESS_CLASSES",
                        {"therundown": {"free-account": "free", "premium-account": "premium"}})
    monkeypatch.setattr(config, "ODDS_PREMIUM_PROVIDER_POLLING_ENABLED", False)

    service = OddsService(OddsDatabase(tmp_path / "account-eligibility-status.sqlite3"))
    keys = service.status()["provider_keys"]["therundown"]["keys"]
    by_group = {item["account_group"]: item for item in keys}

    assert by_group["free-account"]["status"] == "available"
    assert by_group["free-account"]["eligible_for_polling"] is True
    assert by_group["premium-account"]["status"] == "available"
    assert by_group["premium-account"]["eligible_for_polling"] is False
    assert by_group["unknown-account"]["status"] == "available"
    assert by_group["unknown-account"]["eligible_for_polling"] is False
    assert by_group["unknown-account"]["access_class"] == "unclassified"



def test_key_pool_error_identifies_when_only_eligible_keys_are_unavailable():
    pool = ProviderKeyPool("therundown", ["free-account|FreeKey", "premium-account|PremiumKey"])
    lease = pool.acquire(allowed_account_groups={"free-account"})
    pool.mark_failure(lease, status_code=429, message="quota exceeded")
    try:
        pool.acquire(allowed_account_groups={"free-account"})
    except NoAvailableKeys as exc:
        assert "all eligible configured keys are unavailable" in str(exc)
        assert "all configured keys are unavailable" not in str(exc)
    else:
        raise AssertionError("Expected eligible account cooldown")
