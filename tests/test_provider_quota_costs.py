from app.providers.quota_costs import estimate_quota_cost, usage_cost_total, usage_cost_delta


def test_the_odds_api_cost_is_bounded_by_unique_markets_and_regions():
    estimate = estimate_quota_cost(
        "the_odds_api", "odds",
        markets="h2h,spreads,totals", regions="us,us2",
    )
    assert (estimate.unit, estimate.minimum, estimate.maximum) == (
        "requests", 0, 6
    )
    assert estimate.confidence == "upper_bound"


def test_the_odds_api_bookmaker_selection_uses_groups_of_ten():
    estimate = estimate_quota_cost(
        "the_odds_api", "player_props",
        markets=["player_points", "player_assists"],
        regions="us,us2",
        bookmakers="book1,book2,book3,book4,book5,book6,book7,book8,book9,book10,book11",
        events=4,
    )
    assert estimate.maximum == 16


def test_oddize_costs_match_documented_endpoint_units():
    assert estimate_quota_cost("oddize", "odds").maximum == 1
    assert estimate_quota_cost(
        "oddize", "player_props", prop_types=3
    ).maximum == 6
    assert estimate_quota_cost(
        "oddize", "alternate_lines", events=2, alternate_types=2
    ).maximum == 8
    assert estimate_quota_cost("oddize", "account_usage").maximum == 0


def test_oddslink_uses_request_units_and_free_usage_lookup():
    assert estimate_quota_cost("oddslink", "odds").maximum == 1
    assert estimate_quota_cost("oddslink", "account_usage").maximum == 0


def test_therundown_cost_is_unknown_until_response_header_is_observed():
    estimate = estimate_quota_cost("therundown", "odds")
    assert not estimate.is_bounded
    assert estimate.unit == "datapoints"
    assert estimate.confidence == "unknown"


def test_authoritative_observed_cost_overrides_estimate_without_unit_conversion():
    estimate = estimate_quota_cost(
        "oddize", "alternate_lines", events=3, observed_cost="7"
    )
    assert (estimate.minimum, estimate.maximum) == (7, 7)
    assert estimate.confidence == "observed"
    assert estimate.unit == "credits"


def test_unknown_provider_task_fails_closed():
    estimate = estimate_quota_cost("unknown", "unknown_task")
    assert not estimate.is_bounded
    assert estimate.unit == "unknown"



def test_usage_cost_total_prefers_cumulative_provider_metering():
    assert usage_cost_total(
        "oddize", {"credits_cost_total": 7, "credits_cost": 2}
    ) == 7
    assert usage_cost_total(
        "the_odds_api", {"requests_cost_total": 5, "requests_last": "1"}
    ) == 5
    assert usage_cost_total(
        "therundown", {"datapoints_cost_total": 13, "datapoints_total": "8"}
    ) == 13


def test_usage_cost_total_falls_back_to_last_response_and_unknown_stays_unknown():
    assert usage_cost_total("oddslink", {"requests_last": "1"}) == 1
    assert usage_cost_total("therundown", {}) is None



def test_usage_cost_delta_counts_only_costs_since_the_task_started():
    before = {"credits_cost_total": 5, "credits_cost": 2}
    after = {"credits_cost_total": 11, "credits_cost": 2}
    assert usage_cost_delta("oddize", before, after) == 6


def test_usage_cost_delta_is_unknown_when_latest_response_has_no_cost_header():
    before = {"requests_cost_total": 4, "requests_last": "2"}
    after = {"requests_cost_total": 4, "requests_last": None}
    assert usage_cost_delta("the_odds_api", before, after) is None
