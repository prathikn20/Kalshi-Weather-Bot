# Frozen multi-city Baseline 2 comparison

The six new cities use the unchanged `config/baseline2.json` recipe, fitted separately on each station's own earlier visible history. Validation sanity reports both frozen baselines on common dates without selecting candidates. `config/cities.json` records the dates, grids, gates, inference rules and seeds before any new-city test scoring.

## Acquisition and gates

Historical candles are collected raw-only in a separate clean worktree at a fixed commit. A task-wide clock coordinates every raw root. The first archived 429 pauses all task requests for 30 minutes and permanently changes spacing to two seconds; a second stops Kalshi acquisition and PR 2. Completion recovery uses the original raw archive and never repeats a completed request. An incomplete transport body has no completed response and can be resumed.

The public event candlestick endpoint is optional. Its pilot must match per-market rows in quotes, coverage, identities and inferred availability before it is used for later events. Original request, receipt and source identities remain separate. Six-market requests stay below the documented 5,000-period aggregate cap, and truncated responses continue from `adjusted_end_ts`. Event response publication qualifies its manifest identity by ticker while retaining original raw provenance.

Gate A uses the existing collected eligibility and quote checks without a forecast or scoring call. Gate B uses all observed overlap dates, including gate-only acquisition dates. Each city must pass both 95% agreement gates and Gate B's 500-bracket-day minimum before scoring. Input failures and gate failures share the cumulative allowance of two distinct dropped cities.

## Frozen predictions and inference

A persistent task-wide registry claims each new city before model construction, independently of output directory. The first claim locks the analysis commit. Every successful prediction is persisted before scoring-label lookup, then checksummed and made read-only. Existing NYC frozen outputs are replayed with the default comparison loaders and must reproduce every published value and ledger except run timestamps.

The primary blend chooses one weight on 2024-10-24 through 2025-12-31 from the 0.01 grid, breaking ties toward zero. It averages cities within each date before averaging dates. Evaluation uses 2026 dates with at least three scored cities and the shared circular bootstrap: seven-date blocks, 10,000 resamples, seed 20261216. The uniform control chooses its own weight by exactly the same rule on the same panel. Weather information requires negative intervals against both market and control. The original interval bounds are also divided by mean market Brier and multiplied by 100 for scale; this is not a confidence interval for a ratio.

Centered bootstrap p-values use the predeclared finite-resample correction. Model-versus-market comparisons have separate Holm families for each cohort and metric. Secondary per-city weather claims use the maximum of the two negative-direction p-values, followed by Holm across surviving cities and the required interval signs. NYC enters description only and is excluded from every new-city inference family.

The implementation shares the original cohort, validity, gate and scoring loops. Station and series keyword arguments keep NYC defaults; the quote-only reference shares the collected cohort generator. Date block sampling is shared with the original bootstrap without changing its arithmetic, seed or market verdicts.

Provider reference: [event candlesticks](https://docs.kalshi.com/api-reference/events/get-event-candlesticks.md). Task results and complete mutation transcripts are recorded in `state/phase3-cities/report.md` and adjacent ledgers.

## Recorded results

All six new cities passed the input audit and both candle gates; zero cities were dropped. The city rules were first committed as `38616fdcbac61bbbea04dc05e91b601744a2bc8f`, and the analysis ran once at `9b6f8596be125e909b33f7eb7d0b10d77d23b453`. Every frozen prediction/report file passed its checksum and read-only audit. No production source or configuration changed after the first new-city test look.

Validation sanity used the two fixed recipes on common dates and selected nothing:

| Station | Common days | Baseline 1 CRPS | Baseline 2 CRPS |
|---|---:|---:|---:|
| KAUS | 1268 | 1.564720 | 1.340448 |
| KMDW | 1271 | 1.796472 | 1.454699 |
| KDEN | 1270 | 1.782126 | 1.643612 |
| KLAX | 1266 | 1.592976 | 1.388099 |
| KMIA | 1265 | 0.972734 | 0.824914 |
| KPHL | 1270 | 1.467517 | 1.215917 |

**Primary result: blending hurts.** The earlier-date fit chose model weight **0.36**, while the uniform control chose **0.00**. Across **346** evaluation dates in 2026, mean market Brier was **0.108499786**. Blend minus market Brier was **+0.001259852**, with a 95% interval **[+0.000395384, +0.002112821]**: **[+0.3644%, +1.9473%]** of the market mean. The control equals the market, so the blend-minus-control contrast is identical. The model supplied no added weather information under this predeclared test.

The fitting sample was 391 dates and 2,003 city-days, ending 2025-12-31. The fixed three-city evaluation rule excluded 2026-01-12 and 2026-01-13; both had only two scored cities. No sample, weight grid or threshold was changed after the result.

Standalone candle Brier also favors the market after the separate city Holm adjustment in five cities; Miami is not distinguishable:

| Station | Days | Model Brier | Market Brier | Model minus market 95% interval | Holm p |
|---|---:|---:|---:|---|---:|
| KAUS | 678 | 0.122711638 | 0.114980769 | [+0.003803708, +0.011882689] | 0.000799920 |
| KMDW | 689 | 0.123903899 | 0.117021592 | [+0.003688975, +0.010207548] | 0.000599940 |
| KDEN | 677 | 0.124725180 | 0.117569351 | [+0.004036376, +0.010296644] | 0.000599940 |
| KLAX | 643 | 0.121133261 | 0.108565392 | [+0.008478969, +0.016756194] | 0.000599940 |
| KMIA | 682 | 0.101503780 | 0.099972254 | [-0.002514886, +0.005629351] | 0.451354865 |
| KPHL | 679 | 0.125190995 | 0.115011828 | [+0.006572152, +0.013891145] | 0.000599940 |

On collected Brier, the market beats Austin, Chicago, Miami and Philadelphia after Holm; Denver and Los Angeles are not distinguishable. On secondary RPS, the market beats all six on collected days and five on candle history, with Miami again not distinguishable on candles. No model beats the market in an adjusted A comparison.

No secondary city blend shows added weather information after the conjunction/Holm correction. Earlier-date city model weights were AUS 0.42, CHI 0.41, DEN 0.14, LAX 0.12, MIA 0.61 and PHIL 0.15; every uniform weight was zero. These are secondary results and do not replace the shared primary test.

NYC remains description only, from its original already-examined frozen panel: model weight 0.03, control weight 0.00, 346 evaluation dates, mean Brier 0.107575088 for the blend versus 0.107463668 for the market. It entered no new-city inference family. Every published NYC value, daily score and ledger through PR 35 replayed exactly except run timestamps.

The all-zero excess case occurred in 279 Denver and 1,268 Los Angeles validation fits, and in all 782 Los Angeles test fits. Its coefficient stayed zero with a minimum-norm start, and it created no exclusion. The full counts, input/gate exclusions, quarterly market Brier, quarterly model error and fixed NBM 5.0 split are in `state/phase3-cities/report.md`, alongside every per-day ledger.

Acquisition retained 25,015 historical/cutoff raw responses and 408 event/pilot responses. Both complete request-plan reruns made zero HTTP requests and preserved their raw archives and ledgers. The final strict publication replay contained 25,386 candle responses and 2,349,079 rows, including 372 event ranges, with no errors. No Kalshi 429 occurred; filesystem growth high-water remained 5,715,681,280 bytes, below 8 GB.

Validation: 1,019 tests passed with both local real oracles enabled, Ruff and formatting passed, and all 37 deliberate production mutations failed and passed after exact restoration. The fresh environment without `ndfd` imported every module with NumPy and SciPy absent; an eager-import mutation failed there. Complete proof transcripts and the separate PR 1 preservation proofs remain under the task state directory.

Under the predeclared next-step rule, this result points to changing decision time or inputs before adding model complexity. It does not trigger fees or decision-layer work.
