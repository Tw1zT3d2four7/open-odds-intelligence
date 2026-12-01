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



def test_provider_task_decision_explains_preferred_provider_and_fallback():
    from app.providers.capabilities import provider_task_decision

    preferred = provider_task_decision(
        "player_props", "basketball_nba",
        active_providers=["the_odds_api", "oddize"],
        available_providers=["the_odds_api", "oddize"],
    )
    assert preferred["selected"] == "oddize"
    assert preferred["candidates"] == ["the_odds_api", "oddize"]
    assert "preferred provider oddize" in preferred["reason"].lower()

    fallback = provider_task_decision(
        "player_props", "basketball_nba",
        active_providers=["the_odds_api", "oddize"],
        available_providers=["the_odds_api"],
    )
    assert fallback["selected"] == "the_odds_api"
    assert "fallback" in fallback["reason"].lower()

    unavailable = provider_task_decision(
        "scores", "basketball_nba",
        active_providers=["the_odds_api"],
        available_providers=["the_odds_api"],
    )
    assert unavailable["selected"] is None
    assert unavailable["candidates"] == []
    assert "no active provider implements" in unavailable["reason"].lower()

    unavailable_account = provider_task_decision(
        "player_props", "basketball_nba",
        active_providers=["oddize", "the_odds_api"],
        available_providers=[],
        available_account_groups={},
    )
    assert unavailable_account["selected"] is None
    assert unavailable_account["candidates"] == ["oddize", "the_odds_api"]
    assert "none has an available account" in unavailable_account["reason"].lower()


def test_empty_active_provider_list_does_not_expand_to_every_provider():
    from app.providers.capabilities import capable_providers, provider_task_decision

    assert capable_providers("player_props", "basketball_nba", active_providers=[]) == []
    decision = provider_task_decision(
        "alternate_lines", "basketball_nba",
        active_providers=[], available_providers=[],
    )
    assert decision["candidates"] == []
    assert decision["selected"] is None



def test_provider_task_decision_reports_available_account_groups_without_keys():
    from app.providers.capabilities import provider_task_decision

    decision = provider_task_decision(
        "player_props", "basketball_nba",
        active_providers=["oddize", "the_odds_api"],
        available_providers=["oddize"],
        available_account_groups={"oddize": ["account-a", "account-b"]},
    )
    assert decision["selected"] == "oddize"
    assert decision["available_account_groups"] == {
        "oddize": ["account-a", "account-b"]
    }
    assert "api_key" not in repr(decision).lower()
