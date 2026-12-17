# Seven-station data for the frozen Baseline 2 recipe

The six new stations are KAUS, KMDW, KDEN, KLAX, KMIA and KPHL. KNYC is the
preservation reference. This PR publishes inputs and coverage only; it computes
no new-city forecast errors, model scores or candle comparisons.

`kwb.stations` joins the existing station and timezone configuration. CLI product
identities additionally require the issuing office verified in the retained real
responses. Climate days run midnight to midnight in local **standard** time all
year. They begin at 05Z for Eastern, 06Z for Central, 07Z for Mountain and 08Z for
Pacific stations. NBS overnight maximum uses the retained three-hourly temperatures
from climate-day start through 12Z, inclusive: 06/09/12Z for Eastern and Central,
09/12Z for Mountain and Pacific. The fitting code and frozen recipes are unchanged.

## Inputs and availability

- IEM CLI: 2020–2026 annual responses, archived before parsing. Finality requires
  issuance after that station's climate-day end; availability remains issuance
  plus 24 hours. Revisions remain separate records.
- NDFD: existing verified GRIB cache only, containing cells, the original candidate
  keys, D−1 18Z selection and measured L = 900 seconds. There is no downloader
  fallback. Only evidenced native-Fahrenheit reconstruction failures may enter
  `config/ndfd_city_backfill_exceptions.csv`, at most ten per station. Other
  failures raise. One station's permitted failure does not discard other stations.
- NBM: NBP/NBS targets 2020-09-30 through 2026-12-14; original cycles, fixed widths,
  header/key/valid-time checks and LastModified plus five-minute availability.
  New-station identities include station; original KNYC identities stay intact.

Some saved full-object survey responses have no original client request/receipt
times. Their original bytes and served headers remain archived. Recovered cards
carry explicit `original_client_receipt_missing=true`, null client times and the
full archive's SHA-256. Published source identities use the explicit
`survey-archive-receipt-missing:` prefix. No timestamp is inferred from HTTP Date
or filesystem modification time; modeled availability still uses LastModified.
Normal network responses cannot omit client receipt metadata. This exception is
unused metadata, covered by real saved fixtures and a deliberate-fault proof.

## Bounded and resumable acquisition

Every new search first tries KNYC's known position in the same object plus the
station distance from the nearest paired object of that product. If unavailable,
it uses the nearest completed station/product position. Subsequent small probes
use completed absolute positions and observed paired distances. These are hints;
all accepted cards pass the same parser checks.

Searches stop before exceeding six million bytes per station/object or fifteen
million bytes across the object, including earlier KNYC and survey reads. Reaching
a cap falls back to the next eligible cycle and records the reason. Persistent
range coverage also prevents reading a whole object in pieces. Completed requests
and card identities are reused across stations and reruns. Previously capped
objects are never reopened to bypass a budget. Dates are processed chronologically.

The original cold pilot and its failures remain in the task state. A disjoint
240-card pilot of the final search found all 240 cards with 251 requests:
**1.045833 requests/card**, 4,112,384 response bytes and 47.5505 seconds. Its linear
projection is 28,451 requests, 466 MB response bytes and 5,390 seconds for 27,204
cards, plus all original pilot costs. This replaces the initial rough request
estimate; actual acquisition totals are recorded separately.

The task-wide disk guard is shared with the isolated raw candle worker: eight
billion new bytes maximum, twelve billion bytes free minimum, reservations checked
before requests. No files are deleted for space. The candle worker runs from its
own clean pinned commit; its raw bodies are not parsed in this PR.

## Coverage and preservation

Each station/product/date has a usable row or an explicit ledger entry. A city is
unusable when the union of missing CLI/NDFD/NBP/NBS inputs reaches 103 of the 2,054
dates from 2021-05-01 through 2026-12-14. Forecasts must be visible at D−1 18Z; final
numeric CLI labels are checked at the audit cutoff. Product and forecast-only
counts are reported as well. More than two unusable cities stops the task.

The completed audit retains all six new cities. Missing counts on the 2,054 dates:

| Station | CLI | NDFD | NBP | NBS | Union |
| --- | ---: | ---: | ---: | ---: | ---: |
| KAUS | 1 | 2 | 1 | 2 | 5 |
| KMDW | 0 | 0 | 1 | 1 | 1 |
| KDEN | 2 | 0 | 1 | 2 | 4 |
| KLAX | 5 | 3 | 1 | 1 | 9 |
| KMIA | 14 | 1 | 1 | 1 | 16 |
| KPHL | 4 | 0 | 1 | 1 | 5 |

The full NBM stage accounts for 27,204 station/product/dates, with 27,109 usable
selected inputs. Final offline recovery retains 27,131 distinct stored cards,
including alternative cycles; every stored row reconstructs exactly from its raw
identity. A completed rerun makes zero requests and preserves every accounting row
and ledger. The full stage used 29,064 additional requests and 500,219,904 response
bytes, separately from the two retained pilots.

For every new station, the stored null-version survey counts 42 NBP and 43 NBS
cards, including alternative cycles, with target dates from 2026-11-04 through
2026-12-14. The version remains metadata only. Each station also retains four NBP
and two NBS survey-derived cards with explicit missing client receipt times.

The complete stored KNYC rows, including revisions, are compared exactly with a
pre-change snapshot. Both frozen recipes rebuild all 782 original distributions
each at the original cutoffs, once after generalization and once after publication.
These replays write new paths and calculate no new scores. After final archive
recovery, every new NBM row replays exactly from its retained first accepted card;
the completed backfill repeats with zero network requests and an identical corpus.
Final archive recovery also reconciles the selected-input ledger with the newest
usable stored cycle. It retains the original acquisition selection and every
failed attempt, including caps; this reconciliation performs no network requests.

Run operations from the source worktree with `--root` pointing to the main checkout:

```sh
python -m kwb.ops.cities_data nbm --root /absolute/main
python -m kwb.ops.cities_data nbm-finalize --root /absolute/main
python -m kwb.ops.cities_data nbm --root /absolute/main --report-name nbm-rerun.json
python -m kwb.ops.cities_data nbm-replay --root /absolute/main
python -m kwb.ops.cities_data coverage --root /absolute/main
python scripts/replay_phase3_cities_nyc.py --root /absolute/main --output /new/replay/path
```

Local proof transcripts, full coverage ledgers, both pilots, acquisition totals,
two NYC replays and the final report live under `state/phase3-cities/` in main.
