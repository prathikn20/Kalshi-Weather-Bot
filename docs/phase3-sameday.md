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
