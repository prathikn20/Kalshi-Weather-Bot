# Pricing and the collected-days comparison

`fair_values(dist, brackets)` prices a complete integer-temperature partition using
CDF differences. `Bracket` is frozen and has inclusive integer bounds, with None
on an open tail. A served strict `>79` becomes lower=80 and `<72` becomes upper=71.
Validation requires unique tickers, both tails and exact adjacency; a zero-probability
gap is still invalid. CDF limits are checked explicitly, so an invalid distribution cannot receive
invented mass on a tail. Model mass is checked with the existing shared absolute
`1e-9` tolerance and is never normalized.

The ranked probability score averages squared cumulative errors over K-1 thresholds
in explicit temperature order. Brier remains the mean squared error over all six
brackets. Both scores use the same probability validation.

## Acquisition and cutoffs

Raw refresh uses only the read-only GCS downloader on this Mac and the existing
parsers. No VM inspection, settlement collector invocation, authenticated Kalshi
request or order is involved. Exact downloaded object inventories and checksums
remain under `state/phase2-finish/pr3-download-*.json`. The source market and
settlement schemas/validators already on main are not relaxed.

```sh
uv run --locked --group ndfd python -m kwb.ops.download --source kalshi \
  --root /Users/prathik/code/Kalshi-Weather-Bot \
  --manifest /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr3-download-kalshi.json
uv run --locked --group ndfd python -m kwb.ops.download --source kalshi_settlements \
  --root /Users/prathik/code/Kalshi-Weather-Bot \
  --manifest /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr3-download-kalshi_settlements.json
uv run --locked --group ndfd python -m kwb.parse.settlements \
  /Users/prathik/code/Kalshi-Weather-Bot/raw/kalshi_settlements \
  --store /Users/prathik/code/Kalshi-Weather-Bot/data/kalshi \
  --report /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr3-settlement-parse.json
uv run --locked --group ndfd python -m kwb.parse.kalshi \
  /Users/prathik/code/Kalshi-Weather-Bot/raw/kalshi \
  --store /Users/prathik/code/Kalshi-Weather-Bot/data/kalshi \
  --report /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr3-quotes-parse.json
```

The quote download acquired 718 new archives and reconciled 538 existing ones;
the settlement download acquired 33 archives. The settlement parser completed all
33 acquisition chains with no errors or coverage gaps. It retained the existing
MIA exception and reported six trading-metadata `updated_time` revisions on the
November 13 NYC event, with no label revision. These observations remain distinct.

Current references: [market fields](https://docs.kalshi.com/api-reference/market/get-markets),
[historical markets](https://docs.kalshi.com/api-reference/historical/get-historical-markets),
and [fixed-point representation](https://docs.kalshi.com/getting_started/fixed_point_migration).
Dollars remain exact strings through storage; validity and midpoint arithmetic use
Decimal before normalized market probabilities become floats.

## One paired cohort

Each target uses D-1 at 18:00 UTC. Store accessors select only visible quotes and
frozen predictions; no model is refitted or reselected. The frozen prediction file
is checksum-pinned by its manifest, with config commit
`f1fa772672a09ad77a6c7361fd16262fbe91e4cd`. Its complete 782-date coverage is independent
of CLI-label availability. Market scoring uses Kalshi's settled YES outcome,
queried at run time, and does not consult CLI labels.

Before any comparison scoring, the acquisition preflight checks every earlier
observed target date for a settlement. A missing unexcepted settlement before
December 13 stops the run. Missing December 13/14 settlements are instead ledgered
as `not settled at run time`. Excepted events are excluded.

All six brackets need snapshots no more than five minutes old, positive asks and
spreads in [0,0.10], inclusive at both age and spread boundaries. Any invalid bracket
excludes the whole day with a reason. Quote midpoints are divided by their sum;
the raw sum is kept both as an exact decimal string and a float for summaries.
Model probabilities use the same six brackets and day. Snapshot bounds must agree
with settlement bounds; mismatches raise. Nothing fills missing or stale quotes.

Every target in the collected window is either scored or ledgered exactly once.
The recorded receipt outage from 2026-10-11 15:06:50 UTC to 2026-10-28 16:19:06 UTC
is explicit report metadata. Its target-date effects follow actual cutoffs, rather
than excluding an entire calendar range indiscriminately: a pre-outage quote can
score before the outage, and becomes stale afterward.

The common `compare_day` function accepts quote timestamps and an age limit. The
future candle adapter can use period-end quote time and inferred availability with
a 60-minute limit; validity, normalization, scores and verdict remain the same code.

## Fixed inference and reliability

Differences are model score minus market score. A circular moving-block bootstrap
uses seven-day blocks over the ordered scored dates, 10,000 resamples and seed
20261215. The interval uses linearly interpolated 2.5/97.5 percentiles. A negative
upper bound means the model beats the market; a positive lower bound means the
market beats the model; otherwise results are not distinguishable. RPS uses the
same method as a secondary result. Scored-day order and bootstrap choices are fixed
before observing results.

Reliability uses edges 0,0.05,0.1,0.2,0.3,0.4,0.5,0.6,0.7,0.8,0.9,1 for both forecasts.
The report also contains every raw midpoint sum and its distribution quantiles.

```sh
uv run --locked --group ndfd python -m kwb.eval.market_comparison \
  --store /Users/prathik/code/Kalshi-Weather-Bot/data/kalshi \
  --predictions /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr2-test \
  --report /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr3-comparison.json
```

## Property tests and observed mutation failures

All 16 production mutants exited 1 with a behavioral failure; each restored
targeted test exited 0. Transcripts are in `state/phase2-finish/pr3/proofs/`.

| Required property | Test | What it checks | Mutation proof |
|---|---|---|---|
| 1. Pure pricing | `test_fair_values_are_pure_and_cover_every_integer_once_without_normalizing` | Complete integer partition, unchanged inputs and rejection of nonconserving mass | model-normalization: exit 1, restored 0 |
| 2. Paired cutoffs | `test_model_and_market_scores_use_identical_days_brackets_and_decision_cutoffs` | Both scores use one day, six tickers and cutoff; future quotes cannot score | future-quote: exit 1, restored 0 |
| 3. Invalid quotes | `test_any_invalid_bracket_quote_excludes_the_entire_day_with_a_reason` | Any missing, stale, zero-ask, crossed or wide quote rejects the day | spread: exit 1, restored 0 |
| 4. Market mass | `test_market_probabilities_sum_to_one_and_preserve_the_raw_midpoint_sum` | Normalized market mass is one and original midpoint mass remains exact | normalization / raw-midpoint-sum: exit 1, restored 0 |
| 5. Collection gap | `test_the_known_collection_gap_is_ledgered_and_never_bridged` | Outage targets are ledgered and pre-gap quotes become stale | collection-gap: exit 1, restored 0 |
| 6. Complete ledger | `test_every_target_date_is_either_scored_or_ledgered_exactly_once` | Scored and excluded dates are disjoint and exhaustive | coverage: exit 1, restored 0 |

Additional proofs cover structural gaps/tails with zero model mass, strict-tail
conversion, RPS arithmetic, seeded circular blocks, missing earlier settlements,
frozen integrity/cutoffs and observed-date inventory equality at microsecond
boundaries against visible history from a real saved raw response.

A plain snapshot read on a completely published historical prefix returned 12
rows in 0.463 seconds; the comparison keeps the ordinary accessor rather than
adding a quote cache. The expensive refresh work is parsing raw book levels, not
reading the six scoring quotes.

For this refresh, the redundant all-history parse was interrupted after preserving
its atomic publications. A state-only source inventory verified 540 unchanged raw
hours before selecting all 718 new hours plus pagination context for the unchanged
parser. Completed new hours were then reused while three Mac worker processes
parsed the remainder. Split points were checked for empty initial/final pagination
cursors for every configured series. The existing writer lock serializes store
publication. A final source-hash audit is required before scoring; source hashes
are not used to excuse a parser change. No parser or existing source schema was
changed. Canonical full-history commands above remain valid.

## Collected-days result

The fixed verdict is **the market beats the model**. All69 target dates from
2026-10-07 through2026-12-14 are accounted for:51 scored,18 ledgered.

| Score | Model mean | Market mean | Model minus market | 95% block-bootstrap interval |
|---|---:|---:|---:|---|
| BRIER | 0.12366502 | 0.09378501 | +0.02988000 | [+0.01517018, +0.04511031] |
| RPS | 0.12028051 | 0.06892065 | +0.05135985 | [+0.02161875, +0.07989544] |

Both intervals lie above zero. The model/config were not changed in response.
The comparison took17.43 seconds wall time. Refreshed settlements cover all782
NYC target dates throughDecember14, so no settlement was missing at run time.

| Exclusion | Dates | Count |
|---|---|---:|
| Missing bracket quote | Oct7 andOct28 | 2 |
| Stale bracket quote | Oct12 | 1 |
| No collected quotes | Oct13–27 inclusive | 15 |

Final quote-refresh coverage audited **5,524,013 source envelopes across1,258 raw
hours**. All three parser parts completed without errors. Every source hash is
published; no missing quote was filled. Full daily rows and exclusions are in
`state/phase2-finish/pr3-comparison.json` and `pr3-exclusions.csv`.

### Reliability

| Bin | Model count | Model mean p | Model observed | Market count | Market mean p | Market observed |
|---|---:|---:|---:|---:|---:|---:|
| 0–0.05 | 53 | 0.022514 | 0.018868 | 159 | 0.014217 | 0.006289 |
| 0.05–0.1 | 46 | 0.071313 | 0.000000 | 20 | 0.076922 | 0.100000 |
| 0.1–0.2 | 91 | 0.159346 | 0.153846 | 29 | 0.151562 | 0.172414 |
| 0.2–0.3 | 107 | 0.266781 | 0.308411 | 20 | 0.244971 | 0.200000 |
| 0.3–0.4 | 8 | 0.320636 | 0.250000 | 21 | 0.342600 | 0.428571 |
| 0.4–0.5 | 0 | undefined | undefined | 21 | 0.446510 | 0.428571 |
| 0.5–0.6 | 0 | undefined | undefined | 23 | 0.536478 | 0.434783 |
| 0.6–0.7 | 0 | undefined | undefined | 9 | 0.644804 | 0.888889 |
| 0.7–0.8 | 0 | undefined | undefined | 3 | 0.780683 | 0.666667 |
| 0.8–0.9 | 0 | undefined | undefined | 1 | 0.850746 | 1.000000 |
| 0.9–1 | 1 | 0.915155 | 1.000000 | 0 | undefined | undefined |

### Raw midpoint sums

| Quantile | Sum |
|---|---:|
| 0 | 0.950000 |
| 0.05 | 0.975000 |
| 0.25 | 1.000000 |
| 0.5 | 1.005000 |
| 0.75 | 1.027500 |
| 0.95 | 1.045000 |
| 1 | 1.060000 |

Mean raw sum: **1.010000**. Every daily exact sum is retained
in the result rows; only market probabilities are normalized.

Final local checks: **796 tests passed in78.42 seconds**, Ruff lint and format
checks passed, and all16 deliberate mutants failed with restored tests passing.
The forecaster and selected configuration have no changes from the frozen commit.
