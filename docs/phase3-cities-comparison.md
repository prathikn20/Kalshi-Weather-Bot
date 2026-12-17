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
