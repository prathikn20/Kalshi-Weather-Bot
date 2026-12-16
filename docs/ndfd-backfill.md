# NDFD lag measurement and bounded KNYC backfill

Run on the Mac in the Phase 2 worktree with the stable g2c installation already
available. The `ndfd` dependency group remains optional. Code comes from the active
worktree; the commands below keep ignored data and state in the main checkout.

## Arrival measurement

```sh
uv run --locked --group ndfd python -m kwb.ops.download --source ndfd \
  --root /Users/prathik/code/Kalshi-Weather-Bot \
  --manifest /Users/prathik/code/Kalshi-Weather-Bot/state/raw-download-ndfd.json
uv run --locked --group ndfd python -m kwb.ops.ndfd_lag \
  --raw-root /Users/prathik/code/Kalshi-Weather-Bot/raw/ndfd \
  --report /Users/prathik/code/Kalshi-Weather-Bot/state/ndfd-lag-2026-12-15/report.json
```

The existing GCS downloader verifies generation, size, CRC32C and SHA-256.
`store.py` reads loose and compacted envelopes with their original request and
receipt times. Listing bodies are validated before supplying arrival evidence.

UTC five-minute schedule slots group requests into polls. Both the current and
previous date prefixes need one complete pagination chain, without repeated pages
or overlapping keys. Malformed HTTP-200 pages and receipts beyond the collector's
four-minute timeout make a poll unsuccessful. Non-200 attempts cannot supply
sightings, but a valid retry can complete a chain.

A key's first sighting is its minimum page receipt across all valid pages, including
partial polls. Only a successful immediately preceding slot that completely listed
its date prefix and omitted the key makes that sighting uncensored. Filename age
does not censor it. Directory dates can differ from filename dates: coverage uses
the actual key prefix, while delay and availability use the WMO filename time.

Percentiles use empirical nearest ranks, `ceil(q * n)` in sorted uncensored delays.
Round p99 upward to a multiple of 300 seconds for L. The report retains every key,
input envelope hash, censor reason/count, uncensored share, date range, percentiles,
maximum and count above L. Negative delays raise. An empty sample or an uncensored
share below 50% writes the report and exits 2; stop there.

## Inventory and download projection

```sh
uv run --locked --group ndfd python -m kwb.ops.ndfd_survey \
  --cache /Users/prathik/code/Kalshi-Weather-Bot/data/ndfd \
  --report /Users/prathik/code/Kalshi-Weather-Bot/state/ndfd-survey-2026-12-15/report.json \
  --snapshot backfill-survey-2026-12-15 --end 2026-12-14
```

Year-prefix ListObjectsV2 pages reduce request count while preserving complete
pagination and date filtering. Frozen pages are hash-verified on reuse; resume with
the same snapshot, or use a new snapshot to refresh provider evidence. The report
contains every selected key/size/ETag, yearly counts/bytes and filename-time gaps
longer than six hours, including leading/trailing uncovered intervals.

The historical survey found 116,095 YGUZ98 objects totaling 371,791,944,079 bytes,
above the original full-inventory cap. Its nonzero cap exit preserves the complete
inventory. The revised task uses that inventory for the smaller selection below;
it does not authorize downloading all those objects. Other domains, legacy
products, YGUZ97 and recognized `.aux.xml` sidecars are separately counted.
Unknown product names still raise.

```sh
uv run --locked --group ndfd python -m kwb.ops.ndfd_backfill \
  --inventory /Users/prathik/code/Kalshi-Weather-Bot/state/ndfd-survey-2026-12-15/report.json \
  --lag-report /Users/prathik/code/Kalshi-Weather-Bot/state/ndfd-lag-2026-12-15/report.json \
  --cache /Users/prathik/code/Kalshi-Weather-Bot/data/ndfd \
  --store /Users/prathik/code/Kalshi-Weather-Bot/data/nws_forecasts \
  --output /Users/prathik/code/Kalshi-Weather-Bot/state/ndfd-backfill-2026-12-15/full \
  --start 2020-04-16 --end 2026-12-14 --project-only
```

For climate day D, as_of is D-1 at 18:00 UTC. Candidates are CONUS YGUZ98 objects
with filename_time + measured L <= as_of, newest first. Filename-time ties use
key order for reproducibility. At most three candidates are permitted per day.
The projection conservatively counts the union of all three candidates for every
D: 7,299 objects / 22,738,342,563 bytes. Newest candidates alone are 2,433 objects /
7,581,095,562 bytes. The first day precedes the archive's first eligible object.

The command saves and prints the projection before constructing a downloader, then
applies the unchanged 100,000,000,000-byte cap to that projected union. Incomplete
or insufficient inventory and a lag differing from the approved 900 seconds raise.

## Run and resume

Remove `--project-only` from the preceding command to run or resume. A 38-object
pilot averaged 1.020919 seconds per object. Applying that mean to all three possible
candidates plus 25% gives 2.59 hours, below the task's three-hour execution limit.
The full run is therefore authorized; actual counts and durations live in ignored
`full/coverage.json` and `full.log`.

Every download goes through the existing NDFDCache manifest, size/ETag/SHA-256
verification and one-second HTTP gate. The unchanged decoder extracts all periods
for KNYC. Existing climate-day functions require one twelve-hour period per covered
local-standard-time day. Every covered day is stored, including periods outside
the requested decision-day interval.

`select_forecast` tests whether each candidate covers D. Only an absent qualifying
period triggers an older-candidate fallback. Fetch/decode failures are ledgered
with the key, reason and evidence, and end that day's attempt; other days continue.
Exhausted or empty candidates ledger an uncovered D. Every failure remains in the
ledger. Exit status is controlled by the planning-owned exception list described
below. Storage publication faults stop the command immediately. Per-day atomic coverage checkpoints survive
interruption; reruns reconstruct coverage instead of dropping failed days.

A rerun verifies the cached GRIB again and reuses compatible published rows rather
than decoding them again. Changes to the GRIB or lag-report identity fail. Exact
same-input publication retains both Parquet and manifest bytes. Do not delete or
silently replace corrupt/unmanifested cache files; the cache deliberately requires
inspection of interrupted publications.

## Planning-owned failure exceptions

`config/ndfd_backfill_exceptions.csv` has columns `climate_date,key,reason,evidence`
and changes only through planning, like the settlement exceptions list. The two
approved entries identify the archive-start decision on 2020-04-16 (empty key) and
the rejected April 30 object for decision day 2024-05-01. Evidence paths refer to
retained ignored artifacts in the main checkout; those data are not committed.

Every failure is still ledgered. The command exits 0 only if every failed decision
matches its exact date/key identity and every object failure is covered by such a
match. An empty key matches only a date with no attempted object; it is not a
wildcard. Matching uses identity, while reason and evidence document the planning
decision. Malformed entries, duplicate dates and missing reason/evidence raise.

A listed exception for an evaluated date that no longer fails is reported in
`stale_exceptions` and exits 1. A different failed key is both unlisted and leaves
the old entry stale. Exceptions outside a subset run's evaluated dates appear in
`exceptions_outside_run`; they cannot be declared stale without evaluating that
date. Summaries also record matched exceptions, unlisted decision/object failures
and the final exit code. `--exceptions` overrides the file path for isolated tests.

The approved full cached rerun must exit 0 with two matched exceptions, no unlisted
failures and no stale entries, while preserving every shard and manifest byte.

## Forecast boundary and accessor

`NWSForecast` in schemas.py records station, NOAA key, climate date, filename time,
UTC availability, L seconds, measurement-report path/SHA-256, period start/end,
Kelvin, continuous/native Fahrenheit, packing quantum, cell provenance and GRIB
SHA-256. Strict validation enforces available_at == filename_time + L, temperature
conversion, packing reconstruction and KNYC's fixed UTC-5 climate-day containment.

`Store.publish_forecasts` writes one complete object's sorted typed rows to an
immutable Parquet shard, verifies it, fsyncs and atomically publishes a separate
forecast manifest under the supplied store root. A writer lock serializes writers;
conflicting provenance and corrupt existing shards raise. Kalshi tables and their
manifest remain unchanged.

```python
from datetime import UTC, datetime
from pathlib import Path
from kwb.store import Store

rows = Store(Path("data/nws_forecasts")).get_forecasts(
    "KNYC", datetime(2026, 11, 13, 18, tzinfo=UTC)
)
```

The accessor applies inclusive available_at <= as_of and returns all visible
issuances in deterministic order. Naive query times raise. Latest-issuance selection
for D remains in the existing `select_forecast`; `point_records` adapts stored rows
for that function. Downstream models and backtests never open Parquet directly.

## One-month comparison

```sh
uv run --locked --group ndfd python scripts/compare_ndfd_backfill.py \
  --inventory /Users/prathik/code/Kalshi-Weather-Bot/state/ndfd-survey-2026-12-15/report.json \
  --original /Users/prathik/code/Kalshi-Weather-Bot/state/ndfd-point-check-2026-11-15/results.json \
  --cache /Users/prathik/code/Kalshi-Weather-Bot/data/ndfd \
  --output /Users/prathik/code/Kalshi-Weather-Bot/state/ndfd-backfill-2026-12-15/comparison.json
```

Both lags use the same bounded D-1 18:00 UTC selection over October 8–November 14.
The comparison projects the union of both lags before fetching, decodes through the
existing cache, and records old/new keys and values for every change. Old-L rows
are sensitivity evidence only; the forecast table records the measured L.
Do not run comparison and backfill downloaders concurrently: each process has its
own one-second gate. The saved PR #21 observations supply the comparison; no new
IEM labels or station-history backfill are introduced.

## Verification and provider references

```sh
uv run --locked --group ndfd python scripts/prove_ndfd_backfill.py \
  --output /Users/prathik/code/Kalshi-Weather-Bot/state/ndfd-backfill-2026-12-15/proofs
uv run --locked --group ndfd pytest
uv run --locked --group ndfd ruff check .
uv run --locked --group ndfd ruff format --check .
```

Run mutations alone, without concurrent tests. The script changes production code,
requires the selected behavioral test to fail, restores original bytes in `finally`,
then requires a pass. It clears bytecode before each subprocess so rapid same-size
mutations cannot reuse a cached mutant. All transcripts stay ignored under state/.
Real fixtures retain unchanged NOAA GRIB bytes and complete archived arrival pages
with source and fixture hashes. Original collector fixtures remain isolated.

Verified provider/library references:
[NOAA registry](https://registry.opendata.aws/noaa-ndfd/),
[S3 ListObjectsV2](https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html),
[Hypothesis strategies](https://hypothesis.readthedocs.io/en/latest/reference/strategies.html).
