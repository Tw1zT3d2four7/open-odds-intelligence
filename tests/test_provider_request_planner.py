import pytest

from app.providers.request_planner import RequestCandidate, plan_requests


def test_planner_prefers_more_marginal_coverage_per_fraction_of_quota():
    result = plan_requests("player_props", "basketball_nba", [
        RequestCandidate("oddize", "credits", 6, 600, 50, 30, 0, "oddize-free"),
        RequestCandidate("the_odds_api", "requests", 4, 20, 2, 8, 1, "odds-api-free"),
    ])
    assert result["selected"][0]["provider"] == "oddize"
    assert result["selected"][0]["marginal_coverage"] == 30


def test_planner_keeps_native_units_and_does_not_compare_raw_costs():
    result = plan_requests("player_props", "basketball_nba", [
        RequestCandidate("oddize", "credits", 12, 600, 0, 10),
        RequestCandidate("the_odds_api", "requests", 2, 200, 0, 10),
    ])
    assert result["selected"][0]["provider"] == "the_odds_api"
    assert result["selected"][0]["quota_unit"] == "requests"
    assert all(item["quota_unit"] in {"credits", "requests"}
               for item in result["selected"])


@pytest.mark.parametrize("candidate,expected", [
    (RequestCandidate("therundown", "datapoints", None, 100, 0, 10), "Request cost is unknown"),
    (RequestCandidate("oddize", "credits", 2, None, 0, 10), "quota balance is unknown"),
    (RequestCandidate("oddize", "credits", 5, 10, 6, 10), "breach the account reserve"),
    (RequestCandidate("oddize", "credits", 1, 10, 0, 0), "No measurable marginal coverage"),
])
def test_planner_fails_closed_for_unknown_or_unusable_requests(candidate, expected):
    result = plan_requests("player_props", "basketball_nba", [candidate])
    assert result["selected"] == []
    assert expected.lower() in result["rejected"][0]["reason"].lower()


def test_planner_can_select_multiple_only_for_positive_incremental_coverage():
    result = plan_requests("odds", "basketball_nba", [
        RequestCandidate("oddize", "credits", 1, 100, 0, 5),
        RequestCandidate("oddslink", "requests", 1, 100, 0, 3),
        RequestCandidate("therundown", "datapoints", None, 100, 0, 9),
        RequestCandidate("the_odds_api", "requests", 1, 100, 0, 0),
    ], allow_multiple=True)
    assert [x["provider"] for x in result["selected"]] == ["oddize", "oddslink"]
    assert len(result["rejected"]) == 2


def test_planner_is_deterministic_on_ties_using_priority_then_provider():
    result = plan_requests("odds", "basketball_nba", [
        RequestCandidate("oddslink", "requests", 1, 100, 0, 1, 2),
        RequestCandidate("oddize", "credits", 1, 100, 0, 1, 1),
    ])
    assert result["selected"][0]["provider"] == "oddize"


def test_multiple_requests_share_one_account_budget_and_respect_reserve():
    result = plan_requests("odds", "basketball_nba", [
        RequestCandidate("oddize", "credits", 6, 10, 2, 8, 0, "shared"),
        RequestCandidate("oddize", "credits", 4, 10, 2, 7, 1, "shared"),
    ], allow_multiple=True)
    assert len(result["selected"]) == 1
    assert result["selected"][0]["estimated_cost"] == 6
    assert any("combined planned requests" in item["reason"].lower()
               for item in result["rejected"])
