# Reliability rehearsal fixtures

The timestamped gzipped envelope is an unmodified response archived by the
existing ClimateCollector from IEM json/cli.py, station KNYC, year 2027,
on 2026-12-18. Its empty results exercise the early-January live exception.
The exact request, receipt time and body are retained in that envelope.

history.json.gz is a bounded subset of the immutable live seed's validated
NDFD, NBP, NBS and CLI records, target dates from 2026-03-01 through 2026-12-14,
all seven stations. No source values are changed. This bounds CPU training in CI;
the standalone local rehearsal can also use the complete seed.

The replay harness explicitly simulates future clocks, target weather dates and
IEM responses. It reuses retained station-specific raw response templates with
matching validated label fields; all publications and scores are marked replay
and go only to a temporary local bare Git remote.
