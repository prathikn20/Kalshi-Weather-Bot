# IEM climate labels

The collector archives annual KNYC CLI responses unchanged in standard envelopes
under `raw/iem_cli/`. The parser consumes them through `store.py` and publishes
immutable source shards under the explicitly supplied `data/climate/` root.
Reruns preserve rows, shard bytes and the climate manifest. All commands below run
on the Mac in the code worktree; no VM changes are needed.

```sh
uv run --locked --group ndfd python -m kwb.collectors.climate \
  --raw-root /Users/prathik/code/Kalshi-Weather-Bot/raw/iem_cli
uv run --locked --group ndfd python -m kwb.parse.climate \
  /Users/prathik/code/Kalshi-Weather-Bot/raw/iem_cli \
  --store /Users/prathik/code/Kalshi-Weather-Bot/data/climate \
  --report /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr1-rebuild.json
uv run --locked --group ndfd python scripts/check_phase2_climate.py \
  --climate /Users/prathik/code/Kalshi-Weather-Bot/data/climate \
  --settlements /Users/prathik/code/Kalshi-Weather-Bot/data/kalshi \
  --report /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr1-audit.json
```

The collector ran once for 2020–2026. After an overly restrictive draft suffix
validator rejected the real CCA product, the partial store was preserved under
`state/phase2-finish/pr1-partial-climate`. The rebuild reused all seven archived
responses; no second download was made.

## Availability and revision semantics

`ClimateHigh` stores full product identity, high, source identity/hash, request time,
receipt time, product issue time, inferred availability and finality. The parser
recognizes but does not interpret unrelated weather metadata; original values stay
in raw. It rejects unknown fields and invalid label fields rather than coercing
highs. Missing `M` highs become explicit null highs, not fabricated labels.

Availability is product issue time plus 24 hours, marked
`product_issue_plus_24h`; it is distinct from observed receipt. KNYC climate days
end at 05:00 UTC on D+1, using UTC-5 standard time throughout the year. A product
issued exactly at that boundary is final. Preliminary rows remain stored, and their
`label` property is always null. Latest selection occurs after availability
filtering, so a newer preliminary or missing row cannot resurrect an older label.

Product IDs accept only a base heading or a final `(AA|CC|RR)[A-X]` suffix. The
whole ID is the identity: a correction may change its original's high, while
changing a high for the same full ID raises. At the same issue time, the base
heading precedes suffixed versions, then letters progress from A to X. Two suffix
types at one station/day/issue time raise because no ordering between types was
specified. Receipt time breaks only otherwise identical version ties.

The [NWS BBB specification](https://www.weather.gov/tg/bbb) describes the ordered
amendment, correction and delayed forms, distinct from segmented messages. The
[NWS heading specification](https://www.weather.gov/tg/head) places the optional
BBB group after the date/time heading. Segment codes, Y/Z and undocumented forms
remain rejected as required by this task. The [IEM endpoint help](https://mesonet.agron.iastate.edu/json/cli.py?help)
documents station and year parameters. No numeric IEM quota is documented there;
the collector spaces annual requests by one second and does not retry HTTP errors.

Known limit: IEM's annual response retains its latest product and does not give
transmission time. If a correction reuses its original's issue time but was sent
more than 24 hours later, inferred availability would be too early. Preserving the
full identity cannot recover products that IEM replaced before our archive fetch.
These records are an inferred backfill, not measured historical ingestion.

## Inventory and expiration-value audit

All supplied inventory checks passed:

| Quantity | Result |
|---|---:|
| Annual responses | 7 |
| Total stored rows | 2,539 |
| Missing-high `M` rows / duplicate days | 0 / 0 |
| Requested dates, 2020-04-16 through 2026-12-14 | 2,434 |
| Present dates in that range | 2,432 |
| Numeric final rows in that range, ignoring availability | 2,430 |
| Numeric expiration comparisons | 677 |
| Exact CLI/expiration agreements | 677 |

Absent dates are 2025-06-02 and 2025-06-03. Nonfinal dates in range are 2025-06-18
and 2025-11-13; 2026-12-15 is also nonfinal outside the requested range. Products
issued more than 24 hours after day end belong to 2021-02-07 and 2024-09-24.
The former has product ID `202211152026-KOKX-CDUS41-CLINYC`, so its revised high
correctly remains unavailable until November 2022.

The four CCA products are for 2022-09-28, 2024-11-08, 2024-11-09 and 2025-02-02.
The real September 2022 fixture retains high 69 and the full
`202209291704-KOKX-CDUS41-CLINYC-CCA` identity.

Inventory coverage is reported separately from run-time visibility. At this audit
run, December 14's archived high was still unavailable under issue+24h. Models
must use the accessor's actual cutoff, not the inventory audit's explicit maximum
cutoff. The agreement audit uses run-visible final CLI highs and run-visible
settled YES outcomes. It compares only CLI highs with numeric expiration values;
it computes no forecast errors, bias or other model quantities. Among 750 settled
YES events in the existing store through 2026-11-12, four CLI labels were absent
or nonfinal and 69 expiration values were nonnumeric. The resulting 677 comparable
exact highs all agreed. This audit's coverage does not claim fresh December
settlements; PR 3 refreshes bucket history.

## Behavioral tests and deliberate failures

`tests/test_climate.py` uses trimmed real raw responses with unchanged retained
rows and provenance hashes in `tests/fixtures/climate/`. Synthetic revisions modify
those real rows explicitly; they are not claimed observed revision pairs.

Run the proof script alone:

```sh
uv run --locked --group ndfd python scripts/prove_phase2_climate.py \
  --output /Users/prathik/code/Kalshi-Weather-Bot/state/phase2-finish/pr1/proofs
```

It changes production code temporarily, requires the corresponding test to fail,
restores original bytes in `finally`, and requires the restored test to pass.
Failure and restoration transcripts and the machine-readable summary are retained
under that ignored state path. Full-sentence property tests cover raw-body fidelity
and reruns; issue+24h and inclusive visibility; stored nonfinal rows without labels;
revision preservation and same-full-ID conflicts; missing dates and M reporting;
strict station/duplicate/high validation; real CCA identity; same-time correction
ordering; unknown suffix rejection; and mixed suffix types. All production reads
of raw and Parquet remain inside `store.py`.

### Observed mutation results

All 13 mutants exited 1 with a behavioral test failure; every restored targeted test exited 0.

| Mutation | Full-sentence test | Observed failure |
|---|---|---|
| raw-body | `test_unmodified_responses_are_archived_before_parsing_and_reruns_preserve_identical_rows` | `E       assert b'{}' == b'{"results":...6T01:30:20Z"}'` |
| availability | `test_climate_highs_become_visible_exactly_twenty_four_hours_after_product_issue` | `E                           pydantic_core._pydantic_core.ValidationError: 1 validation error for ClimateHigh` |
| inclusive | `test_climate_highs_become_visible_exactly_twenty_four_hours_after_product_issue` | `E       AssertionError: assert [] == [ClimateHigh(...imezone.utc))]` |
| nonfinal-label | `test_products_issued_before_climate_day_end_are_stored_but_never_used_as_labels` | `E       assert False` |
| revision | `test_later_products_preserve_earlier_as_of_values_and_conflicting_highs_raise` | `E       AssertionError: assert [ClimateHigh(...imezone.utc))] == [ClimateHigh(...imezone.utc))]` |
| conflict | `test_later_products_preserve_earlier_as_of_values_and_conflicting_highs_raise` | `E       Failed: DID NOT RAISE ValueError` |
| missing | `test_missing_days_and_missing_highs_are_reported_without_filling` | `E       AssertionError: assert [] == ['2025-06-02', '2025-06-03']` |
| noninteger | `test_wrong_stations_duplicate_days_and_noninteger_highs_raise[decimal]` | `E       Failed: DID NOT RAISE ValueError` |
| duplicate | `test_wrong_stations_duplicate_days_and_noninteger_highs_raise[duplicate]` | `E       Failed: DID NOT RAISE ValueError` |
| cca | `test_a_real_cca_product_parses_and_keeps_its_full_identity` | `E       AssertionError: assert '202209291704...CDUS41-CLINYC' == '202209291704...41-CLINYC-CCA'` |
| same-time-correction | `test_a_correction_sharing_its_originals_issue_time_is_returned_regardless_of_input_order` | `E       AssertionError: assert [ClimateHigh(...imezone.utc))] == [ClimateHigh(...imezone.utc))]` |
| unknown-suffix | `test_an_unknown_suffix_raises` | `E       Failed: DID NOT RAISE ValueError` |
| mixed-types | `test_different_suffix_types_at_the_same_issue_time_raise` | `E       Failed: DID NOT RAISE ValueError` |

After restoration, the required full checks passed: **744 tests passed in 31.43 s**,
Ruff reported no lint errors, and all 94 Python files passed formatting checks.

The first Linux CI run exposed an interaction with the existing compactor RSS
test: climate tests loaded Arrow/DuckDB into the pytest parent before it launched
the compactor. Linux preserves resource-usage metrics across `execve`, so the child
reported the parent's roughly 255 MiB peak for both small and large inputs. See
[getrusage(2)](https://man7.org/linux/man-pages/man2/getrusage.2.html).
The new climate tests now execute their complete property bodies in child pytest
processes, with the parent requiring successful exits. This keeps those allocations
out of the parent; the existing compactor test and its 128 MiB limit are unchanged.
