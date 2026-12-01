import json

from app.providers import oddize, the_odds_api, therundown
from app.providers.oddize import OddizeProvider
from app.providers.the_odds_api import TheOddsAPIProvider
from app.providers.therundown import TheRundownProvider


def test_oddize_accumulates_cost_across_multiple_responses(monkeypatch):
    class Response:
        def __init__(self, cost):
            self.headers = {"X-Credits-Cost": str(cost)}
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return b"{}"

    costs = iter([1, 2])
    monkeypatch.setattr(oddize, "urlopen", lambda request, timeout: Response(next(costs)))
    monkeypatch.setattr(OddizeProvider, "_pace", lambda self: None)
    provider = OddizeProvider("Key")
    provider._request("/odds/latest")
    provider._request("/props/nba")
    assert provider.usage["credits_cost"] == 2
    assert provider.usage["credits_cost_total"] == 3


def test_the_odds_api_accumulates_cost_across_baseline_and_event_requests():
    provider = TheOddsAPIProvider("Key")
    provider._update_usage_headers({"x-requests-last": "3", "x-requests-remaining": "97"})
    provider._update_usage_headers({"x-requests-last": "2", "x-requests-remaining": "95"})
    assert provider.usage["requests_last"] == "2"
    assert provider.usage["requests_cost_total"] == 5


def test_therundown_accumulates_datapoints_across_schedule_and_odds_responses():
    provider = TheRundownProvider("Key")
    provider._update_usage_headers({"X-Datapoints": "4", "X-Datapoints-Remaining": "96"})
    provider._update_usage_headers({"X-Datapoints": "7", "X-Datapoints-Remaining": "89"})
    assert provider.usage["datapoints_total"] == "7"
    assert provider.usage["datapoints_cost_total"] == 11


def test_missing_provider_cost_header_does_not_add_a_zero_charge():
    provider = TheOddsAPIProvider("Key")
    provider._update_usage_headers({"x-requests-last": "3"})
    provider._update_usage_headers({"x-requests-remaining": "90"})
    assert provider.usage["requests_cost_total"] == 3
    assert provider.usage["requests_last"] is None
