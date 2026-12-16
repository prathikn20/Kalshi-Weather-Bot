# NBM text acquisition

KNYC NBP and NBS inputs use D-1 at 18:00 UTC for every target date from
2020-09-30 through 2026-12-14. NBP tries 13Z then 07Z; NBS tries 17Z through
12Z descending. Every candidate must have S3 LastModified plus five minutes at or
before the decision. Receipt time remains separate and never backdates a row.

The collector uses anonymous S3 ListObjectsV2 and single-range GET requests with
If-Match. It verifies status 206, Content-Range, ETag, LastModified and body length.
Every response is archived losslessly as base64 within gzipped JSON before card
extraction or weather parsing. A persistent reservation ledger includes retries,
metadata and unknown partial reads under a decimal ten-GB limit. At most eight
requests run concurrently. A completed raw archive repairs the completion ledger
on restart, avoiding a repeated download after an archive-before-ledger crash.

Nearest known station offsets guide 16-KiB requests, followed by widening. Lexical
search can accelerate discovery but never proves absence: unsorted files are
handled by a bounded overlapping-range search. No whole-file GET is issued.
A range must contain exactly one complete KNYC card with its next station boundary
(or the real object end). Failed isolation falls back to the next eligible cycle;
more than ten such files stops the run. Documented missing cells/rows also fall
back; malformed values or ambiguous meanings raise.

The parser constructs valid UTC times from cycle plus fixed-width FHR cells and
cross-checks each UTC-hour cell. The high is at D+1 00Z, representing the 18 hours
D12Z–D+1 06Z; the 12Z column is the low. NBS TMP at D06, D09 and D12Z is preserved
separately. Native integer Fahrenheit cells are never whitespace-split. Blanks,
-99 and 999 in required cells are unusable, never temperatures. Header version,
product, key and cycle remain in every record.

Immutable checksum-verified Parquet shards are published under a locked atomic
manifest. Store accessors filter available_at inclusively before exposing any
row. Pinned readers preserve every revision and apply each query's cutoff.
Models and evaluations do not open raw files or Parquet directly.

Six committed parser fixtures preserve exact bytes from the prior survey's
full S3 responses. Their original object metadata are retained; synthetic test
receipt times are explicitly identified because the research cache did not retain
actual client timestamps. A separate local test compares these fixtures with the
full cached objects using an independent card-boundary oracle.

References: [NOAA V4.1 card key](https://vlab.noaa.gov/web/mdl/nbm-textcard-v4.1),
[V4.0 card key](https://vlab.noaa.gov/web/mdl/nbm-textcard-v4.0),
[current products](https://vlab.noaa.gov/web/mdl/nbm-text-products),
[S3 GetObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html).
The task's eight-worker ceiling is not a claim about a published NOAA numeric
rate limit. No CLI labels or forecast errors enter this PR.

Run the pilot and backfill using `python -m kwb.ops.nbm_text_backfill` with explicit
--raw-root, --state-root, --store, --output and --seeds paths in the main checkout.
Pass --pilot for the fixed forty-file pilot first. Replay raw history with
`python -m kwb.parse.nbm_text RAW_ROOT --store STORE`.

Some archived cards omit the printed version token. Those rows have
`header_version=null`, `header_version_missing=true`, and lossless original header
bytes. Present malformed versions raise. Version is metadata only: no model,
feature, candidate or cohort depends on it, and no operational version is inferred.
[NOAA dates the 5.1 upgrade to November 3, 2026](https://vlab.noaa.gov/web/mdl/nbm/).
A connection between that upgrade and the absent printed token is not confirmed.

The search limit is six decimal MB of examined ranges per object. Reaching it
ledgers an isolation failure and tries the next eligible cycle. Reading a whole
file in pieces is also a whole-file read and is prohibited. Dates run in
chronological order, using the nearest completed same-product card as a hint.
The versionless-header repair replayed existing raw responses before downloading
anything. The earlier five faulty object searches remain charged to the cumulative
budget but are excluded from the pilot's future-cost rate.

Four additional real range excerpts cover versionless NBP/NBS, V4.0 NBS, and the
07Z NBP layout. Their client timestamps are the actual recorded receipts. The 07Z
card places the target high in a different column from the 13Z card; both are
selected by valid datetime. Availability boundaries are tested for both products,
with and without printed versions, at the boundary and one microsecond either side.

## Completed coverage and acquisition

All 2,267 target dates are accounted for separately for each product (4,534 rows).
NBP has 2,260 usable targets and 7 unusable targets; NBS has 2,259 and 8. Only one
of the 2,054 dates from 2021-05-01 onward lacks either product; each product is
missing on that same date. Three bounded searches reached their caps; those
failures and all attempted fallback cycles remain in the ledger.

| Year/product/version | Targets |
|---|---:|
| 2020/NBP/4.0 | 88 |
| 2020/NBP/unusable | 5 |
| 2020/NBS/4.0 | 87 |
| 2020/NBS/unusable | 6 |
| 2021/NBP/4.0 | 364 |
| 2021/NBP/unusable | 1 |
| 2021/NBS/4.0 | 364 |
| 2021/NBS/unusable | 1 |
| 2022/NBP/4.0 | 364 |
| 2022/NBP/unusable | 1 |
| 2022/NBS/4.0 | 364 |
| 2022/NBS/unusable | 1 |
| 2023/NBP/4.0 | 17 |
| 2023/NBP/4.1 | 348 |
| 2023/NBS/4.0 | 17 |
| 2023/NBS/4.1 | 348 |
| 2024/NBP/4.1 | 136 |
| 2024/NBP/4.2 | 230 |
| 2024/NBS/4.1 | 136 |
| 2024/NBS/4.2 | 230 |
| 2025/NBP/4.2 | 147 |
| 2025/NBP/4.3 | 218 |
| 2025/NBS/4.2 | 147 |
| 2025/NBS/4.3 | 218 |
| 2026/NBP/4.3 | 126 |
| 2026/NBP/5.0 | 181 |
| 2026/NBP/null | 41 |
| 2026/NBS/4.3 | 125 |
| 2026/NBS/5.0 | 182 |
| 2026/NBS/null | 41 |

| Selected product/cycle | Targets |
|---|---:|
| NBP/13 | 2253 |
| NBP/7 | 7 |
| NBS/12 | 1 |
| NBS/14 | 5 |
| NBS/15 | 6 |
| NBS/16 | 210 |
| NBS/17 | 2037 |

Rejected-cycle reasons (not counts of excluded targets):

| Reason | Attempts |
|---|---:|
| object absent | 43 |
| six MB per-object search cap reached | 3 |
| upload unavailable at decision | 265 |

Every unusable target is retained with its per-cycle reasons:

| Target | Product | Reasons |
|---|---|---|
| 2020-10-23 | NBS | object absent (6 cycles) |
| 2020-10-24 | NBP | object absent (2 cycles) |
| 2020-10-24 | NBS | object absent (6 cycles) |
| 2020-10-25 | NBP | object absent (2 cycles) |
| 2020-10-25 | NBS | object absent (6 cycles) |
| 2020-10-26 | NBP | object absent (2 cycles) |
| 2020-10-26 | NBS | object absent (6 cycles) |
| 2020-10-27 | NBP | upload unavailable at decision (2 cycles) |
| 2020-10-27 | NBS | upload unavailable at decision (5 cycles), object absent (1 cycles) |
| 2020-10-28 | NBP | upload unavailable at decision (2 cycles) |
| 2020-10-28 | NBS | upload unavailable at decision (6 cycles) |
| 2021-01-23 | NBP | object absent (2 cycles) |
| 2021-01-23 | NBS | object absent (6 cycles) |
| 2022-01-07 | NBP | upload unavailable at decision (2 cycles) |
| 2022-01-07 | NBS | upload unavailable at decision (6 cycles) |

Version metadata census:

| Product | Selected null-version targets | First/last target | Archived null-version cards | First/last cycle date |
|---|---:|---|---:|---|
| NBP | 41 | 2026-11-04–2026-12-14 | 42 | 2026-11-03–2026-12-13 |
| NBS | 41 | 2026-11-04–2026-12-14 | 43 | 2026-11-03–2026-12-13 |

The archived counts include the extra eligible 07Z NBP and 15/16Z NBS cards
recovered from the interrupted pilot; the selected targets use the newest eligible
cycle. No operational version is inferred. The relation to NOAA's documented
November 3 upgrade remains unconfirmed.

Acquisition recorded **12,174 request attempts**, **373,384,034 response-body bytes**
and **376,392,500 reserved bytes**, including old faulty searches and unknown
partial-read reservations. One separate zero-body HEAD control is reported outside
that ledger. No new whole-file GET was issued; the prior five faulty piecewise
reads remain charged and are documented in the task report.

The repaired 40-file pilot excludes exactly 645 faulty range requests and
164,831,360 bytes from its future-cost rate. Its measured remainder was 410
requests, 31,483,329 bytes and 82.575126 summed request-seconds. The conservative
projection was 46,473.5 requests, 3.569 GB and 9,359.89 sequential request-seconds;
with existing reservations its total-byte projection was 3.770 GB.

A completed backfill rerun made **zero requests** and preserved identical rows and
manifest bytes. Independent replay parsed 4,522 unique product/cycle cards; both
products' stored rows matched the original store exactly. The replay kept 2,791
incomplete/unusable search ranges raw and created no model input from them.

Final checks: **851 tests passed**, including the independent six-full-file oracle.
Ruff lint and format checks passed. Eighteen deliberate production faults failed
with every restored test passing; transcripts remain in the task state directory.
No forecast errors or model scores were computed for this PR.
