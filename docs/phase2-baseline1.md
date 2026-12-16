# Baseline 1: selection and frozen evaluation

Baseline 1 shifts NDFD native integer Fahrenheit by a distribution of past CLI
errors. Every error uses its day's original D-1 18:00 UTC forecast, with a final
CLI label visible at prediction time. A forecast whose inferred availability is
more than 12 hours before its decision is rejected; exactly twelve hours is valid.
The protocol in `forecast/base.py` is unchanged.

## Fitting conventions

Candidates combine trailing 45/90/180/365 calendar days or seasonal ±30/45/60 days
with normal or Gaussian-smoothed empirical errors. Trailing windows include their
left boundary and exclude the target. Seasonal windows compare month/day positions
in the same leap year (2000, 366 slots), wrapping at New Year; February 29 has a
distinct position. Only earlier target dates and visible final labels enter errors.
At least 30 usable errors are required for every fit.

Normal fits use the sample mean and sample standard deviation. The empirical fit
uses Silverman's normal-reference bandwidth `s * (4/(3*n))**(1/5)`. This matches
[SciPy's univariate silverman factor](https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.gaussian_kde.html),
which differs from the robust IQR rule. No SciPy dependency was added; the model
uses standard-library mathematics and [statistics](https://docs.python.org/3.12/library/statistics.html).
Zero variance yields the limiting point mass without an invented spread floor.
Repeated empirical errors are represented by integer counts for efficient CDFs.

Every distribution uses `cdf(x) = G(floor(x)+0.5)`. Integer threshold evaluations
are cached inside each fitted object; the distribution's returned values remain
deterministic. CRPS uses the existing CDF-only adaptive integral and its default
0.001°F finite-interval tolerance. Bounds include the observation and every
Gaussian component plus ten kernel standard deviations and two degrees. A separate
conservative omitted-tail first-moment bound is retained in every score row.
An independent finite integer-CDF sum checks the score in tests.

Standardized errors use the continuous fitted mean and standard deviation: normal
sample SD, or the empirical mixture's population variance plus bandwidth squared.
Bias is reported as observed minus predicted, for both raw NDFD and the corrected
mean. Seasons are DJF/MAM/JJA/SON; seasonal SD is a sample statistic. A zero-spread
fit with a nonzero observed error has an undefined standardized error and is counted
explicitly rather than assigned a numeric replacement.

## Store reads and performance

The plain accessor opened 2,432 forecast shards. Before optimization, measured
reads took 4.925 s including cold imports, then 0.202 and 0.288 s at later cutoffs.
`Store.forecast_reader` and `Store.climate_reader` pin visible records once; every
subsequent cached accessor reapplies its inclusive cutoff. Climate caching retains
all visible revisions, so an earlier query cannot accidentally see the version at
the cache's later horizon. Queries beyond the pinned horizon raise.

All raw and Parquet access remains in `store.py`. Generated and real-store tests
compare both caches with their plain accessors, including one microsecond before,
at and after availability boundaries. The three-day validation-only pilot computed
all 14 candidates in 0.235 s total, with about 0.007 s per day after cache setup.
No NDFD files were downloaded for this PR.

## Selection, test scoring and frozen predictions

The selection command refuses dates outside 2021-05-01–2024-10-23 before scoring.
All 14 candidates are scored on the same eligible validation days; ties use listed
candidate order. The selected configuration is committed before running any real
test-date score. The test command verifies the selected file matches that exact
commit. An exclusive started marker prevents accidental second scoring runs.

Every successful test prediction is frozen **before** inspecting its scoring
label. Thus missing CLI days, including 2025-06-02 and 2025-06-03, remain usable for
market comparisons with Kalshi outcomes. Only the CRPS report requires a final CLI
label visible at its fixed run-time cutoff. The test freezes predictions for the
whole fixed 2024-10-24–2026-12-14 interval; later test predictions may train on earlier
test labels only once those labels are available, exactly as live predictions do.

December 14's high is not visible until the morning of December 16 UTC. If scoring
runs earlier, the day is ledgered as `label not yet available`; scoring does not
wait or bypass the accessor. The forecast can still yield a frozen prediction.

Commands (run from the worktree with explicit main-checkout data/state paths):

```sh
uv run --locked --group ndfd python -m kwb.eval.baseline1 select \
  --forecast-store /Users/prathik/code/Kalshi-Weather-Bot/data/nws_forecasts \
  --climate-store /Users/prathik/code/Kalshi-Weather-Bot/data/climate \
  --output /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr2-validation
# Commit config/baseline1.json and record its hash before the following command.
uv run --locked --group ndfd python -m kwb.eval.baseline1 score-test \
  --forecast-store /Users/prathik/code/Kalshi-Weather-Bot/data/nws_forecasts \
  --climate-store /Users/prathik/code/Kalshi-Weather-Bot/data/climate \
  --output /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr2-test \
  --config-commit COMMITTED_SELECTION_HASH
```

Detailed daily scores, candidate exclusions, common-day exclusions, historical-error
ledgers and frozen prediction parameters remain under ignored state. No test-result
feedback changes the frozen model or its conventions.

## Validation results

All candidates use the same scored dates.

| Candidate | Days | Mean CRPS (°F) |
|---|---:|---:|
| seasonal-30-empirical | 1271 | 1.562630 |
| seasonal-30-normal | 1271 | 1.561202 |
| seasonal-45-empirical | 1271 | 1.565880 |
| seasonal-45-normal | 1271 | 1.566989 |
| seasonal-60-empirical | 1271 | 1.564721 |
| seasonal-60-normal | 1271 | 1.567733 |
| trailing-180-empirical | 1271 | 1.639571 |
| trailing-180-normal | 1271 | 1.638620 |
| trailing-365-empirical | 1271 | 1.606612 |
| trailing-365-normal | 1271 | 1.611887 |
| trailing-45-empirical | 1271 | 1.614743 |
| trailing-45-normal | 1271 | 1.610475 |
| trailing-90-empirical | 1271 | 1.604527 |
| trailing-90-normal | 1271 | 1.599255 |

Selected candidate: **seasonal-30-normal**. Validation summary:

```json
{
  "corrected_mean_bias": 0.019020686417247846,
  "days_scored": 1271,
  "excluded_by_reason": {
    "forecast older than 12 hours": 1
  },
  "maximum_omitted_tail_error_bound": 5.984233840800196e-22,
  "mean_crps": 1.5612022843771134,
  "raw_mean_bias": 0.3005507474429583,
  "raw_ndfd_mae": 2.1966955153422503,
  "standardized_errors_by_season": {
    "DJF": {
      "count": 271,
      "sample_sd": 1.066640004374984,
      "undefined": 0
    },
    "JJA": {
      "count": 368,
      "sample_sd": 1.0072588526248218,
      "undefined": 0
    },
    "MAM": {
      "count": 306,
      "sample_sd": 1.0098170509365025,
      "undefined": 0
    },
    "SON": {
      "count": 326,
      "sample_sd": 0.9131801375266941,
      "undefined": 0
    }
  }
}
```

## Required-property tests and observed failures

Every following production mutant exited 1; each restored targeted test exited 0.
Generated tests run in CI; real-store tests also ran on this Mac using validation
dates only. Full transcripts are in `state/phase2-finish/pr2/proofs/`.

| Mutant / property check | Full-sentence test |
|---|---|
| future-labels-real | `test_changing_future_rows_never_changes_predictions_in_the_real_store` |
| cache-boundary-real | `test_real_cached_reads_equal_plain_accessors_at_microsecond_boundaries` |
| future-labels | `test_changing_future_rows_never_changes_predictions_in_generated_stores` |
| lead-matching | `test_historical_errors_use_only_the_forecast_visible_at_the_original_decision_time` |
| staleness | `test_forecasts_older_than_twelve_hours_produce_neither_predictions_nor_training_errors` |
| integer-cdf | `test_the_integer_high_cdf_obeys_probability_limits_and_inclusive_interval_arithmetic` |
| nonfinal-labels | `test_nonfinal_and_unavailable_climate_highs_never_enter_the_error_set` |
| cache-boundary | `test_cached_store_reads_equal_plain_accessors_at_and_around_availability_boundaries` |
| selection-split | `test_candidate_selection_refuses_every_target_date_after_validation_end` |
| frozen-without-label | `test_every_successful_test_prediction_is_frozen_even_without_a_cli_label` |
| config-commit | `test_test_scoring_requires_the_exact_committed_selection` |
| minimum-count | `test_all_candidates_enforce_the_minimum_and_approved_window_conventions` |
| silverman | `test_all_candidates_enforce_the_minimum_and_approved_window_conventions` |
| decision-time | `test_an_unbackfilled_decision_offset_raises` |

## Frozen test results

The selected config was committed **before** the one test scoring command:
`f1fa772672a09ad77a6c7361fd16262fbe91e4cd`. The model and configuration were not changed after these results.

All **782 test dates** produced frozen predictions, including both missing CLI days.
CRPS scored **777** days. The five exclusions are:

| Date | Reason |
|---|---|
| 2025-06-02 | missing CLI high |
| 2025-06-03 | missing CLI high |
| 2025-06-18 | nonfinal or missing climate high |
| 2025-11-13 | nonfinal or missing climate high |
| 2026-12-14 | label not yet available |

Test summary:

```json
{
  "corrected_mean_bias": -0.18719677795789932,
  "days_scored": 777,
  "excluded_by_reason": {
    "label not yet available": 1,
    "missing CLI high": 2,
    "nonfinal or missing climate high": 2
  },
  "maximum_omitted_tail_error_bound": 5.651046357343377e-22,
  "mean_crps": 1.4418458975213317,
  "raw_mean_bias": 0.23423423423423423,
  "raw_ndfd_mae": 2.0720720720720722,
  "standardized_errors_by_season": {
    "DJF": {
      "count": 193,
      "sample_sd": 0.8273174402502305,
      "undefined": 0
    },
    "JJA": {
      "count": 181,
      "sample_sd": 0.964399231413239,
      "undefined": 0
    },
    "MAM": {
      "count": 184,
      "sample_sd": 1.0136806437452641,
      "undefined": 0
    },
    "SON": {
      "count": 219,
      "sample_sd": 0.873918873608582,
      "undefined": 0
    }
  }
}
```

Test scoring took 8.212 seconds and ran once. Prediction/report files are read-only;
`frozen-manifest.json` records their hashes and the config commit. The predictions SHA256 is
`4e601eef02777308792b7b1f151b2a377b982f54b1f9ce5e7611a9f04690da59`. The label cutoff was `2026-12-16T02:27:13.942135+00:00`.

The pre-freeze full checks passed: **772 tests in 48.08 seconds**, Ruff lint
and formatting. Fourteen deliberate production faults failed their tests and all
restored tests passed. Detailed per-day validation/test exclusions and training
ledgers remain in ignored state; no raw data, state or model output is committed.
