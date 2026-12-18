# Plan

Assumes 8 to 10 hours per week (unconfirmed). Interfaces for all phases are fixed in CLAUDE.md. Implementation is planned one phase ahead.

## Phase 0 and 1: collection and spike (in progress)

Raw-first storage means collection can start before the schema is known. Order books are not archived anywhere we know of, so every day without collection is lost backtest data. Start the dumpers first; run the spike in parallel.

### Raw dumpers (done)

1. Done. `collectors/kalshi.py`: every 60 seconds, fetch open markets and order books for every city's daily-high series. Write raw JSON. Live on the VM (2026-10-07, 2026-11-07).
2. Done. `collectors/nws.py`: every 30 minutes, fetch the `api.weather.gov` forecast for each Kalshi settlement site. Write raw JSON. Live on the VM (2026-11-07).
3. Done. `deploy/`: systemd services for both on a GCP e2-micro (2026-11-07). Bounded hourly compaction of `raw/` (2026-11-10). Backup is daily persistent-disk snapshots (2026-11-07) plus an hourly write-once upload of compaction archives to a GCS bucket (2026-11-11). This data cannot be re-downloaded, so the backup is required.
4. Done. CI runs uv, ruff and pytest, including property tests, on every push and pull request (2026-10-07), and fails on a stale uv.lock (2026-11-12).
5. Done. NDFD arrivals collector: logs when each AWS NDFD MaxT file first appears, to measure when archived NWS forecasts became available. Live on the VM (2026-11-13).

Done when both dumpers have run unattended on the VM for 24 hours and the backup has synced. Met.

### Spike (notebooks only)

Each question ends with a one-line answer in `docs/decisions.md`.

1. Answered (2026-11-13). Bracket structure: six-market integer-°F partitions (four inclusive two-integer brackets plus two strict tails) in every KX event, both CLI and TWC periods. `notebooks/03_market_structure.ipynb`.
2. Answered (2026-11-13). Climate day: NWS CLI uses local standard time year-round; TWC's window is not established.
3. Partly answered (2026-12-15). Kalshi serves settled markets, trades and candlesticks (1, 60 and 1,440 minutes, with YES bid and ask) for past markets; its documentation lists no past order books. Public unauthenticated rate limits are undocumented.
4. Answered (2026-12-16). GEFS, HRRR and NBM on AWS: coverage, fields, publication delay and cost are in `docs/phase3-input-survey.md`.
5. Answered. Whether an archive of past NWS forecasts exists: AWS NDFD (`noaa-ndfd-pds`), evaluated in `notebooks/02_nws_forecast_archive.ipynb` (2026-11-13, source switch).
6. Answered (2026-11-15, superseding 2026-11-13). City choice: New York City (KXHIGHNY, KNYC). Los Angeles led on volume but failed the pre-registered KLAX NDFD check on MAE; it is the first candidate when cities are added.
7. Answered (2026-11-12, refining 2026-11-07). Settlement source: what KX* series settle on, how The Weather Company's maximum relates to the NWS CLI value, and when the series switched.

### Parsers, store and heartbeat (scope cut 2026-11-14)

Only what the Phase 2 target needs runs before Phase 2.

1. Done (2026-11-14, PR #17). `schemas.py` and Kalshi parsers for the configured series: raw markets and order books to Parquet, partitioned by date, rerunnable over all history, reading loose files and compaction archives alike.
2. Done (2026-11-14, PR #17). `store.py` accessors, with a test that no row with `available_at > as_of` is ever returned.
3. Done. Settlement collector: daily raw-first archive of settled markets (live settled window for all discovered series; historical tier backfilled once and rescanned weekly for the configured series), with its parser, `get_settlements` and an exceptions list for events without exactly one YES.
4. Done (2026-11-15, PR #20). Heartbeat for the Kalshi collector: a VM timer checks every 5 minutes that fresh Kalshi market and order-book envelopes are on disk and pings an external dead-man's switch (healthchecks.io), which emails when pings stop or report failure.
5. After the Phase 2 target: `collectors/obs.py` (station observations) and `collectors/climate.py` (Daily Climate Report). Phase 2 uses IEM history for observations and CLI highs; `nws_forecasts` is built with NDFD point extraction in Phase 2.

Done when a DuckDB query returns, for any past moment in the collection window, every Kalshi market snapshot and order book the bot could have seen at that moment, and the leakage test passes. Met (2026-11-16, PR #26): full-history parse with an independent raw-envelope oracle; gaps are listed in the coverage ledger.

## Phase 2: baselines and scoring (target mid-January 2027)

Backfill NDFD MaxT and IEM CLI highs (ASOS history is deferred to Phase 3). Point extraction (PR #21) selects the CONUS grid and each station's cell; the first city is NYC (KNYC) after the KLAX check (2026-11-15). Baseline 1: bias-corrected NWS with a spread, using NWS forecasts from the AWS NDFD archive for both backfill and live. Baseline 2 moved to Phase 3 and is built from NBM text, not GEFS member counting (2026-12-16); the Phase 2 target needs only Baseline 1. Build `eval/scoring.py` (CRPS, per-bracket Brier, reliability diagrams) before any neural work.

Done when there is a number for whether Baseline 1 beats market-implied probabilities on collected days. Target: mid-January 2027 (moved 2026-12-15; the mid-December date was self-set, not an application deadline). Met (2026-12-16, PR #31): the market beats Baseline 1 on 51 collected days.

## Phase 3: neural post-processor (January to February 2027)

Inputs come first: Baseline 2 uses NBM text forecasts (2026-12-16), and the neural model must beat it. Before any neural work, the frozen Baseline 2 recipe runs on all seven configured cities and a blend test checks whether it adds information to the market price (2026-12-16). Implements the same `Forecaster` protocol. Trained with CRPS or NLL on archived seasons (reference: Rasp and Lerch, 2018). Split by date. PyTorch on CPU, one model pooled over seven cities (2026-12-17).

Done when it beats both baselines on CRPS on a held-out season, or the reason it doesn't is understood and logged. Met (2026-12-17, PR #38): the neural model beats Baseline 2 on the 2024-10-24 to 2026-12-14 test period. It beats Baseline 1 only by way of Baseline 2, which was compared with it for NYC.

## Phase 3b: live forecast log (from 2026-12-17)

Both frozen models publish daily forecasts for all seven cities before the outcome, through GitHub Actions. Done when 90 live dates are scored and the preregistered comparison is reported.

## Phase 4: pricing, decisions, backtest (on hold since 2026-12-17, with Phases 5 and 6: no edge shown at 18:00 UTC on D-1)

`pricing.py` (fair values built in Phase 2 for the market comparison) and `decide.py` as pure functions. EV after fees, minimum edge threshold, capped sizing. Fill simulator fills only at prices present in stored order books.

Done when the backtest runs the exact `decide()` that live trading will.

## Phase 5: paper trading (unscheduled)

`decide()` runs live on a schedule timed to forecast releases, logs every intended order with its inputs, executes nothing. Monitoring for feed staleness and calibration drift, plus kill switch. Small capped real stake only after several weeks of paper trading that matches backtest behavior.

## Phase 6: market-making mode (unscheduled)

Quotes around fair value, widened under uncertainty and ahead of forecast releases, with inventory limits.
