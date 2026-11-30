from app.providers.capabilities import capable_providers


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
