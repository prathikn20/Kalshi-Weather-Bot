# Same-day price test

Does a simple forecast built from day D's own observations add information to the
Kalshi daily-high price on day D? This is a pass/fail test with no orders and no
decision layer.

## Observations

`kwb.collectors.asos` archives routine and special METARs from
[IEM](https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?help), one station
and UTC year per request. `kwb.parse.asos` publishes them for `get_observations`.

- **Availability is assumed, not measured.** Neither IEM nor NCEI records when a
  report arrived. A report is visible 30 minutes after its valid time.
- **Temperature comes only from the remarks T group**, in tenths of a degree Celsius.
  Reports without one keep a null temperature. The six-hour maximum group is not read.
- **Only original reports are returned.** For a correction (COR), the archive keeps the
  corrected text under the original valid time and drops the report it replaced. Using
  it would assume the corrected value was known on time. Two messages merged into one
  row, and rows the archive filled in later (`IEM_GHCNH`), are excluded for the same reason.

```sh
uv run python -m kwb.collectors.asos --raw-root raw/iem_asos
uv run python -m kwb.parse.asos raw/iem_asos --store data/iem_asos --report state/phase3-sameday/asos.json
```

## Forecast for the remaining hours

`kwb.collectors.nbh_text` archives station cards from NBM hourly text (NBH): temperature
and its printed spread for each of the 25 hours after a cycle. For every decision time it
keeps the newest card that was already visible, trying cycles two, three and four hours
old. Cards tried and not yet visible stay in the raw archive too.

- A card is visible five minutes after S3's LastModified, the same rule as NBS and NBP.
- Raw files are one gzipped JSON-lines file per target date, `raw/nbm_nbh/YYYY-MM-DD.jsonl.gz`,
  holding each byte-range response unmodified. One file per response would mean about 50,000 files.
- `NBHForecast` is a separate model, not a subclass of `NBMTextForecast`. That class requires a
  daily-high period, and an hourly card has none.

```sh
uv run python -m kwb.collectors.nbh_text --raw-root raw/nbm_nbh --end 2026-12-24
uv run python -m kwb.parse.nbh_text raw/nbm_nbh --store data/nbm_nbh --report state/phase3-sameday/nbh.json
```

## Same-day prices

`kwb.ops.sameday_candles` writes one request plan per city from archived settled markets.
Each request runs from a market's opening to 15:00 local standard time on its own day, the last
decision, so no later price is ever downloaded. The plan covers 2024-08-24 to 2026-12-24.
The two months before 2024-10-24 are only for rehearsing the report.

The requests run in GitHub Actions in a **private** repo, `kwb-sameday-data`, from
`deploy/sameday-data.yml`. Kalshi's Developer Agreement (section 3.1) forbids sharing its data,
so the workflow refuses to run in a public repo. A 50-request pilot comes first. Then the cities
run one at a time at one request per second, and any response other than 200 stops the run.
The last job attaches one archive per city to a release in that private repo.
