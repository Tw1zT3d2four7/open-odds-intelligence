import threading
import time

from fastapi.testclient import TestClient

from app import main


def test_scheduled_refresh_runs_when_enabled(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(main.config, "ODDS_PROVIDER", "the_odds_api")
    monkeypatch.setattr(main.config, "ODDS_REFRESH_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main.service, "auto_refresh_schedule", lambda: {"the_odds_api": 0.01})
    monkeypatch.setattr(main.service, "provider_sports_due_for_auto_refresh", lambda: [("the_odds_api", "nfl")])
    monkeypatch.setattr(main.service, "mark_auto_refresh", lambda names: None)
    monkeypatch.setattr(type(main.service), "configured", property(lambda self: True))
    monkeypatch.setattr(main.service, "refresh", lambda **kwargs: called.set() or {
        "ok": True, "provider_results": {"nfl": {"providers_succeeded": ["the_odds_api"]}}
    })
    monkeypatch.setattr(main.service, "mark_auto_refresh", lambda names, sport=None: None)

    with TestClient(main.app):
        assert called.wait(timeout=1)


def test_scheduled_refresh_stays_disabled_by_default(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(main.config, "ODDS_REFRESH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(main.service, "auto_refresh_schedule", lambda: {})
    monkeypatch.setattr(type(main.service), "configured", property(lambda self: True))
    monkeypatch.setattr(main.service, "refresh", lambda **kwargs: called.set() or {"ok": True})

    with TestClient(main.app):
        time.sleep(0.05)
    assert not called.is_set()


def test_discord_webhook_evaluates_stored_quotes_when_provider_polling_is_off(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(main.config, "ODDS_REFRESH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(main.config, "DISCORD_ALERT_REFRESH_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main.config, "DISCORD_WEBHOOK_URL", "https://discord.example/webhook")
    monkeypatch.setattr(main.service, "auto_refresh_schedule", lambda: {})
    monkeypatch.setattr(type(main.service), "configured", property(lambda self: True))
    monkeypatch.setattr(main.service, "evaluate_alerts", lambda: called.set() or 0)
    refresh_called = threading.Event()
    monkeypatch.setattr(main.service, "refresh", lambda **kwargs: refresh_called.set() or {"ok": True})

    with TestClient(main.app):
        assert called.wait(timeout=1)
    assert not refresh_called.is_set()


def test_scheduled_refresh_failure_is_exposed_in_service_status(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(main.config, "ODDS_PROVIDER", "the_odds_api")
    monkeypatch.setattr(main.config, "ODDS_REFRESH_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main.config, "DISCORD_WEBHOOK_URL", "")
    monkeypatch.setattr(main.service, "auto_refresh_schedule", lambda: {"the_odds_api": 0.01})
    monkeypatch.setattr(main.service, "provider_sports_due_for_auto_refresh", lambda: [("the_odds_api", "nfl")])
    monkeypatch.setattr(type(main.service), "configured", property(lambda self: True))
    monkeypatch.setattr(main.service, "_last_error", None)

    def failing_refresh(**kwargs):
        called.set()
        raise RuntimeError("scheduled provider failure")

    monkeypatch.setattr(main.service, "refresh", failing_refresh)
    with TestClient(main.app):
        assert called.wait(timeout=1)
        time.sleep(0.02)
        assert "scheduled provider failure" in main.service.status()["last_error"]


def test_limits_scheduler_sleeps_only_until_persisted_cooldown_expires(monkeypatch):
    import asyncio
    import pytest

    sleeps = []
    monkeypatch.setattr(main.limits_monitor, "refresh", lambda: {"ok": True})
    monkeypatch.setattr(main.limits_monitor, "status", lambda: {
        "next_refresh_seconds": 7,
    })

    async def fake_to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def fake_sleep(delay):
        sleeps.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)
    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main._limits_refresh_loop())
    assert sleeps == [7]


def test_provider_refresh_intervals_are_tracked_independently(tmp_path, monkeypatch):
    from app.database import OddsDatabase
    from app.service import OddsService

    monkeypatch.setattr(main.config, "ODDS_PROVIDER", "therundown")
    monkeypatch.setattr(main.config, "ODDS_PROVIDERS_EXPLICIT", True, raising=False)
    monkeypatch.setattr(main.config, "ODDS_PROVIDERS", [
        "therundown", "the_odds_api", "retired_provider", "oddize", "oddslink"
    ], raising=False)
    monkeypatch.setattr(main.config, "THERUNDOWN_API_KEY", "Rundown-Key")
    monkeypatch.setattr(main.config, "THERUNDOWN_API_KEYS", "", raising=False)
    monkeypatch.setattr(main.config, "THE_ODDS_API_KEY", "Odds-Key")
    monkeypatch.setattr(main.config, "THE_ODDS_API_KEYS", "", raising=False)
    monkeypatch.setattr(main.config, "ODDIZE_API_KEY", "Oddize-Key", raising=False)
    monkeypatch.setattr(main.config, "ODDSLINK_API_KEY", "OddsLink-Key", raising=False)
    monkeypatch.setattr(main.config, "ODDSLINK_API_KEYS", "", raising=False)
    monkeypatch.setattr(main.config, "RUNDOWN_REFRESH_INTERVAL_SECONDS", 3600)
    monkeypatch.setattr(main.config, "ODDS_REFRESH_INTERVAL_SECONDS", 86400)
    monkeypatch.setattr(main.config, "ODDIZE_REFRESH_INTERVAL_SECONDS", 86400, raising=False)
    monkeypatch.setattr(main.config, "ODDSLINK_REFRESH_INTERVAL_SECONDS", 86400, raising=False)

    service = OddsService(OddsDatabase(tmp_path / "provider-intervals.sqlite3"))
    assert service.auto_refresh_schedule() == {
        "therundown": 3600,
        "the_odds_api": 86400,
        "oddize": 86400,
        "oddslink": 86400,
    }
    assert service.active_provider_names() == [
        "therundown", "the_odds_api", "oddize", "oddslink"
    ]
    assert set(service.providers_due_for_auto_refresh()) == {
        "therundown", "the_odds_api", "oddize", "oddslink"
    }
    service.mark_auto_refresh(["the_odds_api", "oddize"])
    assert set(service.providers_due_for_auto_refresh()) == {
        "therundown", "oddslink"
    }


def test_provider_sport_refresh_timestamps_are_independent(tmp_path, monkeypatch):
    from app.database import OddsDatabase
    from app.service import OddsService

    monkeypatch.setattr(main.config, "ODDS_PROVIDER", "therundown")
    monkeypatch.setattr(main.config, "ODDS_PROVIDERS_EXPLICIT", True, raising=False)
    monkeypatch.setattr(main.config, "ODDS_PROVIDERS", ["therundown"], raising=False)
    monkeypatch.setattr(main.config, "THERUNDOWN_API_KEY", "Rundown-Key")
    monkeypatch.setattr(main.config, "THERUNDOWN_API_KEYS", "", raising=False)
    monkeypatch.setattr(main.config, "ODDS_SPORTS", ["americanfootball_nfl", "basketball_nba"])
    monkeypatch.setattr(main.config, "RUNDOWN_REFRESH_INTERVAL_SECONDS", 3600)

    service = OddsService(OddsDatabase(tmp_path / "provider-sport-intervals.sqlite3"))
    assert set(service.provider_sports_due_for_auto_refresh()) == {
        ("therundown", "americanfootball_nfl"),
        ("therundown", "basketball_nba"),
    }
    service.mark_auto_refresh(["therundown"], sport="americanfootball_nfl")
    assert service.provider_sports_due_for_auto_refresh() == [("therundown", "basketball_nba")]


def test_manual_refresh_reports_existing_provider_work_without_starting_duplicate(tmp_path):
    from app.database import OddsDatabase
    from app.service import OddsService

    service = OddsService(OddsDatabase(tmp_path / "refresh-lock-status.sqlite3"))
    assert service.status()["provider_work_in_progress"] is False

    assert service._refresh_lock.acquire(blocking=False)
    try:
        result = service.refresh()
        assert result["ok"] is False
        assert result["skipped"] is True
        assert result["in_progress"] is True
        assert "not started" in result["error"]
        assert service.status()["provider_work_in_progress"] is True
    finally:
        service._refresh_lock.release()

    assert service.status()["provider_work_in_progress"] is False
