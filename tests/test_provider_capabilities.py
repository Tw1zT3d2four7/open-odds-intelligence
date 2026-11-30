from app.providers.capabilities import capable_providers, select_preferred_provider


def test_capabilities_select_only_providers_implementing_requested_task():
    active = ["therundown", "the_odds_api", "oddize", "oddslink"]
    assert capable_providers("scores", active_providers=active) == ["therundown"]
    assert capable_providers("player_props", active_providers=active) == [
        "the_odds_api", "oddize"
    ]
    assert capable_providers("posted_market_limits", active_providers=active) == [
        "oddslink"
    ]


def test_capabilities_respect_sport_support_and_active_provider_order():
    active = ["oddslink", "oddize", "therundown", "the_odds_api"]
    assert capable_providers("odds", "tennis_atp", active_providers=active) == [
        "oddslink", "therundown", "the_odds_api"
    ]
    assert capable_providers("odds", "basketball_nba", active_providers=active) == active
    assert capable_providers("scores", "basketball_nba", active_providers=active) == [
        "therundown"
    ]


def test_capabilities_reject_unknown_tasks_and_providers():
    assert capable_providers("made_up_task", active_providers=["therundown"]) == []
    assert capable_providers("odds", active_providers=["unknown"]) == []


def test_optional_provider_task_intervals_are_independent_and_persisted(tmp_path):
    from datetime import datetime, timedelta, timezone
    from app.database import OddsDatabase
    from app.service import OddsService

    service = OddsService(OddsDatabase(tmp_path / "provider-task-intervals.sqlite3"))
    assert service._provider_task_due("oddize", "player_props", "basketball_nba", 86400)
    assert not service._provider_task_due("oddize", "player_props", "basketball_nba", 86400)
    assert service._provider_task_due("oddize", "alternate_lines", "basketball_nba", 86400)
    assert service._provider_task_due("oddize", "player_props", "baseball_mlb", 86400)

    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    service.db.set_state(
        "provider_task_last_attempt:oddize:player_props:basketball_nba", old
    )
    assert service._provider_task_due("oddize", "player_props", "basketball_nba", 86400)


def test_player_props_prefers_batched_provider_and_falls_back_when_unavailable():
    active = ["the_odds_api", "oddize", "therundown"]
    assert select_preferred_provider(
        "player_props", "basketball_nba",
        active_providers=active,
        available_providers=["the_odds_api", "oddize"],
    ) == "oddize"
    assert select_preferred_provider(
        "player_props", "basketball_nba",
        active_providers=active,
        available_providers=["the_odds_api"],
    ) == "the_odds_api"
    assert select_preferred_provider(
        "player_props", "basketball_nba",
        active_providers=["the_odds_api"],
        available_providers=["the_odds_api", "oddize"],
    ) == "the_odds_api"
    assert select_preferred_provider(
        "scores", "basketball_nba",
        active_providers=active,
        available_providers=["the_odds_api"],
    ) is None
