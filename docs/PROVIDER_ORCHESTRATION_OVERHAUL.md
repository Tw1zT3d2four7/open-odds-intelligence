# Provider Orchestration Overhaul

## Goals

Odds Intelligence selects the provider and endpoint that best serves each data task while maximizing useful coverage per request and preserving account-specific quota. Providers are capabilities, not independent polling loops.

## Hard constraints

- Work only on `dev-overhaul`; do not create additional branches.
- Do not modify `dev` or `main` during this work.
- No live provider requests in CI, unit tests, or development validation.
- Do not change credentials, quota cooldowns, or user environment configuration.
- Do not delete, rebuild, compact, or rewrite the production odds archive as part of this overhaul.
- Keep existing source attribution and historical quote data.
- Any production smoke test requires explicit operator approval and a documented request budget.

## Required architecture

### 1. Capability registry

Represent each provider/endpoint with explicit metadata:
- supported task (core odds, event odds, props, alternate lines, historical odds, scores/results, limits);
- supported sports, markets, regions, and bookmaker coverage;
- request shape and batching support;
- documented quota unit and request-cost function;
- response freshness/delay characteristics;
- required account entitlement/plan assumptions;
- incremental/delta support and pagination behavior.

Capabilities must be based on adapter code and provider documentation. Unknown costs or unsupported features fail closed; never guess.

### 2. Request planner

For each requested task and sport:
1. Determine missing/stale data and required coverage.
2. Filter providers by verified capability and configured account eligibility.
3. Estimate request cost using provider-specific quota units.
4. Rank candidates by expected new usable coverage per quota unit, freshness, and reliability.
5. Avoid a request if it adds no meaningful coverage or exceeds configured reserve.
6. Record the decision and reason before execution.
7. Execute only the selected minimal request set.
8. Reconcile actual quota headers/usage and returned coverage afterward.

A provider may be selected for one task and not another. The planner must not treat all providers as interchangeable.

### Explainable task decisions

Each sport refresh persists an admin-side `provider_decisions` record for
core odds, player props, alternate lines, scores, and posted market limits. It
shows capable candidates, currently available eligible account groups,
selected provider(s), and the reason. Only non-secret account-group labels are
recorded; API keys and credential fingerprints are never included. Core odds queries each eligible available source
once because sources add complementary sportsbook coverage; specialized tasks
use task-specific preference and fallback rules. The admin workspace renders these decisions alongside per-task quota usage
and core-odds provider quota metering. The subscriber-safe status projection
omits these operational diagnostics.

### 3. Quota/account ledger

Track each credential/account independently. Distinguish configured, eligible, available, cooling down, quota exhausted, authentication rejected, and unknown. Persist provider-reported reset and remaining values without conflating different quota units. Do not clear cooldowns merely because a dashboard key card looks configured.

### 4. Scheduling

Schedule by task + provider/account + sport (and endpoint where required), not one provider-wide success timestamp. Partial success for one sport must not suppress retries for another. Respect provider minimum intervals, data delay, event start times, and documented reset windows.

### 5. Merge and provenance

Merge only validated observations. Preserve source/provider/account attribution, source update timestamp, fetch timestamp, and event identity. A failed or empty provider response must never erase valid observations from another source. Deduplicate requests when an existing fresh observation already satisfies the task.

### 6. Scores/results

Treat results as a distinct task with its own provider capability and quota budget. Validate event identity, completion state, final score, and corrections before settlement. Never assume an odds endpoint or provider is suitable for scores without verified support.

### 7. Observability

Admin diagnostics must expose provider/account/task/sport status, last attempt, last success, next due, request count, estimated and actual quota cost, coverage added, and precise failure reason. Subscriber-facing diagnostics remain hidden.


### Verified quota cost models

The cost model lives in `app/providers/quota_costs.py` and deliberately keeps
native units separate. It returns bounded estimates only where endpoint pricing
is documented; otherwise it fails closed and waits for authoritative response
headers.

- **The Odds API:** featured odds are billed by unique returned markets ×
  regions; explicit bookmaker lists count in groups of ten. Event-odds props
  are event-by-event and use the same returned-market × region rule. Empty
  responses are free. Preflight estimates are upper bounds, not assumed actual
  charges. See the [official v4 usage guide](https://the-odds-api.com/liveapi/guides/v4/).
- **Oddize:** latest odds = 1 credit; each props request = 2 credits; each
  alternate-lines event/market request = 2 credits. Metadata and account-usage
  calls are free. The response `X-Credits-Cost` remains authoritative. See
  [Oddize endpoint costs](https://oddize.com/odds-api) and its
  [API reference](https://oddize.com/api/v1/docs).
- **OddsLink:** odds polling is represented in request units, with the
  response's `x-requests-last` preferred as the actual charge. Account-usage
  calls are excluded from the monthly allowance. See the
  [official usage reference](https://oddslink.app/docs/api-reference/operations/getaccountusageforsession/).
- **TheRundown:** billed datapoints depend on returned event, score, and price
  rows. No preflight number is invented; the adapter records `X-Datapoints`
  from each response. See the [official quickstart and billing explanation](https://therundown.io/docs/quickstart).

Adapter usage snapshots now retain cumulative response costs across all requests made by one provider instance during a sport refresh. This prevents multi-request adapters (notably TheRundown schedule + odds and event-by-event player props) from reporting only the final response's charge. The per-response header remains available alongside the cumulative total; when a cost header is missing, no zero-cost request is invented.

Successful optional player-props and alternate-line tasks also retain per-task
quota deltas in the admin provider diagnostics. These are calculated from the
cumulative meter before and after that task, using the provider's native unit;
The Odds API props estimate remains a returned-market upper bound unless
per-response headers provide the actual total. Failed or unmetered calls are
not mislabeled as zero-cost.

The deterministic request planner is implemented in
`app/providers/request_planner.py`. It ranks optional task requests by
marginal coverage per fraction of the candidate account's usable remaining
allowance. It never compares raw credits, requests, and datapoints; each cost
is normalized only against the remaining balance in that same native unit.
Unknown cost or balance, zero marginal coverage, and reserve breaches fail
closed. Player-props planning uses the provider's endpoint shape (Oddize's
batched prop-type calls versus The Odds API's event-by-event calls), then pins
the selected eligible account group for the baseline fetch so the subsequent
optional task uses the account whose quota was evaluated. The plan and rejected
candidate reasons are attached to the per-sport admin provider decision.

Core odds intentionally remain multi-source: each eligible source can add
distinct sportsbook prices and is merged with provenance. Specialized tasks
use the planner to choose the most efficient eligible request rather than
polling every provider. Provider-reported actual usage remains authoritative.

## Implementation sequence and acceptance gates

1. **Audit (no behavior changes):** map each adapter's endpoints, request parameters, cost accounting, supported coverage, and error mapping against official documentation.
2. **Pure planning model:** capability registry and deterministic planner with fixtures; zero network access.
3. **Quota accounting:** account-scoped quota units, cooldown reasons, reset handling, and compatibility tests.
4. **Task/sport scheduling:** independent success/failure checkpoints and due-time calculations.
5. **Adapter execution integration:** planner-selected minimal requests, response validation, provenance-preserving merge.
6. **Scores/results strategy:** independent capability-based score source and correction-safe settlement.
7. **Admin diagnostics:** expose decisions and efficiency without leaking credentials.
8. **Offline end-to-end verification:** recorded fixtures, fake clocks, mocked HTTP, SQLite temporary databases, concurrency tests, and migration tests.
9. **Release gate:** full CI, application verification, Docker build/publish to the isolated `:dev-overhaul` tag. No deployment or production API smoke test without approval.

## Test policy

All tests must use recorded/synthetic provider responses and mocked transports. CI must fail if a test attempts outbound provider network access. Add assertions for request counts and quota-unit consumption. A live smoke test is optional, separately approved, and capped to the smallest useful request.

## Optional endpoint cadence

Optional tasks are scheduled independently from baseline odds. Oddize player props
and alternate-line endpoints each persist a per-sport last-attempt timestamp, so
repeated manual odds refreshes do not repeatedly spend quota on those endpoints.
Defaults are 24 hours and can be changed with
`ODDIZE_PROPS_REFRESH_INTERVAL_SECONDS` and
`ODDIZE_ALTS_REFRESH_INTERVAL_SECONDS` (minimum one hour). The attempt is
persisted before the request so transient endpoint failures cannot create a
rapid request loop.

## Definition of done

- Provider choice is task-specific and explainable.
- Request planner demonstrably maximizes marginal coverage per quota unit on fixture scenarios.
- Account quotas and cooldowns remain isolated.
- Partial sport failures retry independently.
- Empty/failed refreshes cannot erase valid merged data.
- Scores/results are independently sourced and validated.
- Dashboard freshness is provider/sport/task-specific.
- All automated tests pass without live API calls.
- `dev-overhaul` CI and isolated image publication succeed.
- No changes have been made to `dev` or `main`.
