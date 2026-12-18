# Daily forecast log

The frozen Baseline 2 and pooled neural model forecast KNYC, KAUS, KMDW, KDEN,
KLAX, KMIA and KPHL. The workflow on main attempts publication at 18:23, 20:23
and 23:23 UTC, with manual dispatch available. It uses CPU dependencies from the
committed lock and never calls Kalshi or places orders.

## Inputs and forecasts

Every target D uses the fixed D−1 18:00 UTC cutoff, even when a job starts late.
NDFD availability is filename time + 900 seconds; NBM availability is S3
LastModified + five minutes; final CLI availability is issuance + 24 hours.
These are the existing modeled availability rules, not client receipt times.
Receipt times are retained separately. NOAA data are public NODD forecasts;
parsed weather features here are derived products, not unaltered NOAA products.

`forecast-log` is an orphan branch. Its compact `history/seed.json.gz` never
changes. New small `history/days/` files add selected inputs and CLI revisions.
Accessors in store.py enforce cutoff filtering. Baseline 2 refits daily; the
neural model reuses its quarter's weights. A new quarter runs the unchanged
two-stage recipe and seeds at the first target-day cutoff, saving the weights
and a canonical training-row SHA-256 rebuilt from the history on each run. The
hash includes a format version, station, date, label, anchor, every mask and all
features except day_sin/day_cos, whose values are already determined by the date. Q4 2026 starts from the original October fit.

`forecasts/D.json` contains the cutoff, actual run time, code and recipe hashes,
station features, both distributions, source provenance and explicit failures.
Missing station inputs are never filled. Already-published dates are not replaced.
The log retains the NBM cards actually used and CLI rows, plus NDFD object keys,
ETags, sizes, availability and SHA-256. Full acquisition responses are archived
before parsing and uploaded as 90-day Actions artifacts using the runtime artifact
token, without adding a repository token permission. Artifact expiration leaves
permanent hashes and the compact retained inputs on the branch.

## Publication and missed dates

Only the live command on main may write live candidates to `forecast-log`.
Between 04:30 and 18:00 UTC it prints `no eligible target date` and writes nothing.
Before 04:30 it targets the current UTC date; after 18:00 it targets tomorrow.
Forecast preparation precedes a fast-forward-only push. A failed preparation
changes no remote branch. Concurrent publishers retain the winning date and
preserve other additive commits; workflow concurrency also limits overlap.

A forecast becomes live only when `receipts/D.json` links its introducing commit
to the repository activity API's GitHub-server `timestamp`, strictly before
04:30 UTC on D. Git commit timestamps are not publication evidence. Confirmation
can be retried from the original push activity after a crash; a late push remains
missed permanently. Until confirmation it cannot enter live scores.

`start/live.json` records the first confirmed on-time target. Missed-date records
begin the following day, and are added on subsequent eligible runs when deadlines
have passed. Pre-start dates can supply training inputs but never live forecasts.

## Fixed scores and the one look

A station-day is scored once against its first captured final CLI label visible
under the existing rules. Later revisions get new label files and never change a
score. Labels still absent at 00:00 UTC on D+10 are permanently missing. A date
settles when every station with a forecast is scored or permanently missing;
at least four paired station scores are required to qualify.

The comparison uses the first 90 qualifying dates in target-date order, after
all earlier live dates settle. The workflow only records scores; it never computes
a verdict. Before 90 dates any running averages are **not a result**.

The local command is:

```sh
uv run --locked --group ndfd --group neural python -m kwb.eval.live_log \
  --log-root /absolute/path/to/forecast-log-checkout --output /new/result.json
```

It refuses early inference, Actions execution and a second claim in the same log
checkout, including when a different output path is supplied. Preserve its
exclusive `one-look-started.json`; do not restart the experiment from a new clone.
The preregistration in `config/live1.json` fixes seven-date circular blocks,
10,000 resamples, seed 20261218 and PR 38's 95% interval verdict rule.

## Checking operation

Check **Actions → Daily forecast log**, the latest forecast, its GitHub activity
receipt, station failure reasons, and additive score/label files on `forecast-log`.
A green duplicate run may have no new forecast. A failed confirmation leaves a
candidate pending until a later eligible run recovers it.

GitHub schedules run on the default branch, may be delayed or dropped under
load, and public scheduled workflows can be disabled after 60 inactive days.
GitHub's documentation does not settle whether bot commits on a non-default log
branch reset that inactivity timer. Do not rely on them to keep the schedule alive.
Check the workflow state with:

```sh
gh workflow view live-log.yml
gh api repos/prathikn20/Kalshi-Weather-Bot/actions/workflows/live-log.yml --jq .state
```

If disabled, use **Actions → Daily forecast log → Enable workflow**, or
`gh workflow enable live-log.yml`, then manually dispatch in an eligible window.
The workflow has only `contents: write`; unspecified scopes are none. Its token
pushes do not trigger push workflows. It cannot enable itself with that scope.

The branch-only push trigger always selects replay mode. It writes only to the
seeded `forecast-log-rehearsal` branch. Live refuses that branch; replay/dry-run
refuse `forecast-log`. Every replay forecast, receipt and score is excluded from
live inference. The runner rehearsal checks the same ten Q4 dates at seven
stations, reports every named feature difference and maximum forecast differences, retrains October's quarter and
commits the replay weights and their forecast differences.

Feature comparison is exact for all weather features, anchors, reasons and masks.
Only day_sin/day_cos may differ off macOS, by at most 1e-15; macOS remains exact.
This allowance never rounds or alters prediction inputs.

## Provider and GitHub references

- [NOAA NDFD bucket and public access](https://registry.opendata.aws/noaa-ndfd/)
- [NOAA NBM buckets and public access](https://registry.opendata.aws/noaa-nbm/)
- [S3 GET, ranges and conditional requests](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html)
- [IEM CLI API](https://mesonet.agron.iastate.edu/json/cli.py?help)
- [Repository activity API: server timestamp, commit/ref and contents-read permission](https://docs.github.com/en/rest/repos/repos#list-repository-activities)
- [Schedules, delays, dropped runs and inactivity](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
- [Explicit token permission scopes](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#permissions)
- [Token pushes do not trigger push workflows](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow#triggering-a-workflow-from-a-workflow)
- [Manual dispatch registration](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)
- [Enabling disabled workflows](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows)
- [Artifact upload and retention](https://github.com/actions/upload-artifact)

## Rehearsal measurements

The runner checked all 70 station-days and rebuilt 15,001 quarterly training
rows across 2,150 dates. Mac and Linux produced the same canonical training hash.
Only 14 named feature differences occurred in the ten-date panel, all calendar
values within 1.11e-16. The full calendar diagnostic found 57 differing month-days.
Largest frozen-forecast differences on Linux were 2.53e-10 F in center, 5.65e-10 F
in spread and 5.53e-11 in CDF, below the preregistered platform limits.

The successful cold runner rehearsal, including retraining, replay publication,
server-time confirmation and scoring, took 5m55s. A real acquisition/preparation
pilot took 74.2s for the four-date startup gap and prepared 85,420 bytes. A
one-target-day increment from those retained real inputs, plus the actual
seven-station replay scores, label files and receipt, measured **53,002 bytes**.
Quarterly weights and initial seeding are outside the normal-day size target.

## Reliability warnings

The live path accepts a current-year empty IEM archive only on January 1–5 and
records `no reports yet`. Empty older-year archives and other empty dates raise;
the generic parser and store keep their original strict behavior.

Committed quarterly weights remain in use if a rebuilt training hash changes.
A new `warnings/` file records both hashes and every changed canonical row. The
Q4 legacy reference comes from the Git tree that first committed its weights;
new quarterly fits also retain a canonical row snapshot as a separate immutable
file. Changes during creation of a new fit still raise before publication.

If an existing CLI product ID is served with a different value, the first stored
value remains authoritative for training and scoring. A warning retains both
observations; existing scores and log files are never rewritten. These warnings
also appear in the workflow job summary via `GITHUB_STEP_SUMMARY`, without another
token permission or secret. Source errors for the target date keep the existing
failure and missing-input behavior.
