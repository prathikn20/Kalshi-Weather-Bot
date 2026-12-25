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
