# Candle history comparison

The 2026-12-16 amendment replaces the pilot's original per-bracket freshness
limit. Each bracket keeps its latest visible candle since opening, at any age;
the event needs at least one visible candle ending within60 minutes of decision
time. A missing bracket is `missing bracket quote`; an inactive event is
`no recent event activity`. Markets opening after D-1 18:00UTC are ledgered, and
the decision time never moves. The 60-minute event boundary is inclusive.

The frozen Baseline1 config remains
`f1fa772672a09ad77a6c7361fd16262fbe91e4cd`. Frozen predictions cover all782 test
dates, independently of CLI labels; neither the model nor its config is refitted.
The collected-days result remains separate: market beats model on51 days,
Brier difference+0.02988000, 95% interval[+0.01517018,+0.04511031].

## Acquisition and inferred availability

This Mac makes unauthenticated GET requests at most once per second, under one
raw-root lock and a persistent request-start clock. Every complete HTTP response
is archived losslessly before interpretation in a standard envelope under
`raw/kalshi_candles/`. Any non200 response stops without retry, including429.
Incomplete/no-response transport interruptions may be resumed; they have no
fabricated completed response. Recovery reconciles the completion ledger with
actual raw archives, with complete gzip files published atomically so interrupted
writes cannot masquerade as responses. A crash between archive and ledger cannot repeat a
completed request. The20 completed pilot requests are reused.

The archived cutoff response has market_settled_ts=2026-10-16T00:00:00Z. Earlier
settled markets use the historical endpoint; later ones use the series endpoint.
Requests use period_interval=1 from market opening through decision time, with
inclusive overlaps if a span needs splitting below5,000 periods. Both parsers
preserve exact closing YES bid/ask dollar strings. Trade-price nulls remain raw
trade metadata; they never invent missing quotes. Duplicate overlap periods
must agree, and their source provenance remains available.

`MarketCandle.available_at` is period end+60seconds, marked
`period_end_plus_60s`. Observed requested/received times and source hashes are
separate. An18:00 candle is therefore invisible until18:01; the17:59 candle is
visible exactly at18:00. This lag is inferred, not a measured ingestion delay.

Immutable per-response Parquet shards are published behind a locked atomic
manifest. Every query cutoff lives in store.py; visibility is filtered before
latest-period selection. Event-pruned accessors have parity tests at±1µs against
plain accessors. The gate's snapshot-history accessor also matches plain reads
from a real saved market response at these boundaries.

References, verified before acquisition: [historical endpoint and schema](https://docs.kalshi.com/api-reference/historical/get-historical-market-candlesticks.md),
[live endpoint and schema](https://docs.kalshi.com/api-reference/market/get-market-candlesticks.md),
and [settlement-based cutoff routing](https://docs.kalshi.com/api-reference/historical/get-historical-cutoff-timestamps.md).
Live OHLC fields use dollar suffixes and count fields use fp suffixes; historical
fields omit them. Public numeric unauthenticated rate limits remain undocumented.
The synthetic include_latest_before_start option is never requested.

## Pilot and mandatory gates

The original20-request pilot contained10tails and10middle brackets,16historical
and4live, across five dates. It returned1,588 candles, omitting2,956 already-visible
minute periods. There were292 interior gaps bounded by zero-volume candles with
unchanged, constant bid/ask OHLC. One bracket out of20(5%) had no candle within
60minutes; it was73minutes old. This triggered the original quiet-minute stop.
The user subsequently authorized the revised event rule and two agreement gates,
before any candle score was computed.

Both gates passed before historical scoring. GateA's denominator is the fixed
306 bracket-days from PR3's51 scored dates; missing candles would count as
mismatches. GateB examines every collected target's snapshots from market opening
through decision time, including December15/16 beyond the scoring period. It
compares the latest candle visible at each snapshot receipt, rather than using
an end-of-day quote or advancing through a missing minute.

| Gate | Matches / denominator | Share | Required |
|---|---:|---:|---|
| A: bid AND ask within$0.01 | 306/306 | 100% | >=95% |
| B: latest visible candle older than10min | 7403/7442 | 99.475947% | >=95%, >=500 snapshots |

| GateB age band | Matches | Count |
|---|---:|---:|
| (10,30] minutes | 5543 | 5582 |
| (30,60] minutes | 1184 | 1184 |
| Over60 minutes | 676 | 676 |

GateB's588 snapshots before any visible candle are reported separately; they
cannot satisfy the “latest visible candle older than10minutes” predicate.
All56 observed target dates are accounted for, including late-open targets whose
pre-decision window is empty. All39 GateB mismatches, their timestamps, age bands
and raw-source identities are retained in the local report. No mismatch is removed
for quote spread or another scoring eligibility rule.

## Shared scoring and reporting

The adapter calls PR3's unchanged compare_day with max_age spanning the whole
open period, after applying the event guard. PR3's spread/ask/crossing checks,
market-only normalization, raw midpoint retention, Brier/RPS, reliability and
fixed bootstrap/verdict functions are reused. Model probabilities are never
normalized. Missing earlier quoted settlements still stop; December13/14 missing
settlements would be ledgered as `not settled at run time`.

The full history and targets strictly before2026-10-07 get separate summaries.
They are never pooled with the collected-days result. Quarter and CLI-through-
2026-08-13 versus TWC-from-2026-08-14 tables contain descriptive means and counts,
without new model selection or a collection of subgroup significance claims.

The complete acquisition, scores and separate precollection result are reported below.

## Required tests and mutation evidence

Twenty-three deliberate production mutants failed, with each restored test passing;
complete failure/restoration transcripts are under state/phase2-finish/pr4/proofs.
The proof runner is scripts/prove_phase2_candles.py.

| Property | Full-sentence test | What it checks / observed fault |
|---|---|---|
| Inferred availability | test_candles_become_visible_exactly_sixty_seconds_after_period_end | Exact inclusion and±1µs parity; lag and inclusive cutoff faults fail |
| Latest visible bracket | test_each_bracket_uses_the_latest_visible_candle_since_open_without_a_bracket_age_limit | Future and before-open periods cannot replace the latest visible quote; reversed selection fails |
| Shared comparison | test_candle_comparisons_reuse_the_collected_day_validity_scoring_and_verdict_functions | Adapter must invoke shared compare_day with its rejection and whole-open max_age; bypass fails |
| Late opening | test_missing_brackets_and_late_open_markets_are_ledgered_without_moving_the_decision_time | No later-time substitution; disabling opening guard fails |
| Resume equivalence | test_a_resumed_real_candle_run_has_identical_rows_to_an_uninterrupted_run | Both real endpoint fixtures yield identical complete rows after archive/ledger crash; replaying completed requests fails |
| Exact event boundary | test_the_event_activity_guard_accepts_exactly_sixty_minutes_and_rejects_one_microsecond_more | 60minutes passes; +1µs fails; strict-boundary mutant fails |
| Quiet old bracket | test_an_old_quiet_bracket_is_kept_when_another_bracket_in_the_event_is_active | A3-hour-old bracket is retained in an active event; using oldest event time fails |
| Both gates block scores | test_either_failed_agreement_gate_blocks_the_scoring_call | Each failed gate blocks the actual history entrypoint before input reads or score calls; separate gate-bypass mutants fail |

Additional proofs cover exact95% and500 boundaries, raw UTF8/binary preservation,
one-second pacing across resumes,429 archival without retry, overlap conflicts,
separate nonoverlap reporting and snapshot-history cutoff parity. Both trimmed real
response fixtures retain all fields of their first/last candles and receipt metadata.

## Limits

Candle quotes provide no book depth and cannot establish fills. Availability is
inferred. An active event does not independently prove that each quiet bracket's
quote still exists at every minute; the two pre-scoring gates empirically check
this assumption on the collected overlap. No unobserved minute rows are created.
Future archival revisions cannot be reconstructed if they were overwritten before
collection; observed raw revisions/conflicts fail loudly.

## Documented fractional opening times

The archived July31 2026 event has six markets opening at15:25:32.967579UTC onJuly30. All4,185 responses at the pause and all4,704 market metadata rows were surveyed; these six were the only integer-request/fractional-open mismatches. Candle query parameters are integer Unix seconds, while market open_time is a date-time supporting fractions. The draft parser now admits exactly floor(open_time) as its earliest query bound; the adapter continues to require candle period end >= the precise open. No quote or inferred availability is shifted. A trimmed real fixture and reverting-validator mutation prove this documented precision case. Existing main validators were unchanged. Sources: [query parameters](https://docs.kalshi.com/api-reference/market/get-market-candlesticks.md), [market timestamp format](https://docs.kalshi.com/api-reference/market/get-market.md), [RFC3339 fractional seconds](https://datatracker.ietf.org/doc/html/rfc3339#section-5.6).

## Historical results

The market beats the model in the full eligible history and in the separately reported period strictly before2026-10-07. The collected51-day verdict remains separate; these results are never pooled. Model/config and frozen predictions are unchanged.

| Cohort / score | Days | Model | Market | Difference | 95% interval |
|---|---:|---:|---:|---:|---|
| Full history BRIER | 710 | 0.12625775 | 0.11163157 | +0.01462618 | [+0.01109282, +0.01809849] |
| Full history RPS | 710 | 0.12598900 | 0.09730283 | +0.02868618 | [+0.02269027, +0.03452756] |
| Before2026-10-07 BRIER | 641 | 0.12635001 | 0.11356394 | +0.01278607 | [+0.00943145, +0.01615048] |
| Before2026-10-07 RPS | 641 | 0.12713846 | 0.10059636 | +0.02654210 | [+0.02057385, +0.03231141] |

All782 targets are accounted for:710 scored and72 ledgered. The nonoverlap period has713 targets,641 scored and the same72 exclusions. All69 targets from2026-10-07 onward score from candles under the approved revised rule. Missing CLI June2/3 2025 remain frozen and eligible; CLI labels do not filter these results.

| Exclusion reason | Days |
|---|---:|
| market opened after decision time | 6 |
| no recent event activity | 5 |
| spread above 0.10 | 61 |

The complete daily exclusions are retained in state/phase2-finish/pr4-exclusions.csv. Nothing is filled or shifted to a later decision time.

### Descriptive quarter and settlement-period means

| Group | Days | Model Brier | Market Brier | Model RPS | Market RPS |
|---|---:|---:|---:|---:|---:|
| 2024-Q4 | 52 | 0.125640 | 0.125357 | 0.118088 | 0.110390 |
| 2025-Q1 | 68 | 0.130025 | 0.108334 | 0.125901 | 0.091459 |
| 2025-Q2 | 83 | 0.136343 | 0.127283 | 0.159045 | 0.127526 |
| 2025-Q3 | 83 | 0.119602 | 0.110669 | 0.100429 | 0.086068 |
| 2025-Q4 | 78 | 0.128617 | 0.108214 | 0.119323 | 0.084539 |
| 2026-Q1 | 88 | 0.134088 | 0.120651 | 0.149208 | 0.119757 |
| 2026-Q2 | 91 | 0.123854 | 0.115284 | 0.135893 | 0.107329 |
| 2026-Q3 | 92 | 0.115142 | 0.098711 | 0.107969 | 0.081802 |
| 2026-Q4 | 75 | 0.124386 | 0.093239 | 0.113028 | 0.066291 |
| NWS CLI through 2026-08-13 | 587 | 0.127156 | 0.115690 | 0.128987 | 0.103410 |
| TWC from 2026-08-14 | 123 | 0.121969 | 0.092263 | 0.111683 | 0.068157 |

### Full-history reliability

| Bin | Model n | Model mean p | Model observed | Market n | Market mean p | Market observed |
|---|---:|---:|---:|---:|---:|---:|
| 0–0.05 | 739 | 0.021765 | 0.023004 | 1498 | 0.024226 | 0.013351 |
| 0.05–0.1 | 586 | 0.077154 | 0.046075 | 520 | 0.071849 | 0.073077 |
| 0.1–0.2 | 1246 | 0.155443 | 0.137239 | 673 | 0.148214 | 0.145617 |
| 0.2–0.3 | 1395 | 0.246020 | 0.274552 | 590 | 0.252149 | 0.237288 |
| 0.3–0.4 | 239 | 0.326146 | 0.364017 | 597 | 0.347010 | 0.363484 |
| 0.4–0.5 | 28 | 0.471900 | 0.428571 | 296 | 0.435413 | 0.479730 |
| 0.5–0.6 | 5 | 0.543980 | 0.400000 | 54 | 0.537534 | 0.518519 |
| 0.6–0.7 | 6 | 0.660435 | 0.500000 | 18 | 0.639501 | 0.888889 |
| 0.7–0.8 | 4 | 0.733380 | 0.250000 | 8 | 0.756146 | 0.875000 |
| 0.8–0.9 | 4 | 0.842012 | 0.750000 | 6 | 0.866254 | 0.666667 |
| 0.9–1 | 8 | 0.959678 | 0.500000 | 0 | undefined | undefined |

Raw midpoint-sum distribution (full history):

| Quantile | Sum |
|---|---:|
| 0 | 0.860000 |
| 0.05 | 0.975000 |
| 0.25 | 1.010000 |
| 0.5 | 1.035000 |
| 0.75 | 1.050000 |
| 0.95 | 1.085000 |
| 1 | 1.205000 |

Mean raw midpoint sum: **1.032141**. Exact daily sums and the separate precollection reliability/sum tables remain in pr4-history.json.

### Final acquisition and verification

All4,656 planned history requests are complete. Including12 additional GateB brackets outside the scoring window and one cutoff control query, raw history has4,669 unique request keys and4,669 responses, all HTTP200. The parser produced500,807 rows from4,668 candle responses. Every raw-source hash and every published Parquet checksum passed the final audit. Total archived response bodies:157,948,527bytes; gzip envelopes:6,867,950bytes. No429 occurred. Five incomplete/no-response transport interruptions before the precision pause resumed only unfinished requests; the final484-request resume took488.76seconds.

Final local checks:819tests passed in44.82seconds, Ruff lint/format clean, all23 deliberate mutations failed and restored tests passed. The full parse and both fresh gates ran before any candle score. GateA remained306/306; GateB remained7403/7442. The API precision repair was confined to the new draft parser and backed by a real fixture; existing main validators were unchanged.
