# Pooled neural post-processor

This forecasting experiment compares a pooled seven-station neural model with the
frozen Baseline 2 recipe. It makes no trading claim. The original task and approval,
progress, complete scores, weights, ledgers and mutation transcripts live locally
under `state/phase3-neural/` in the main checkout.

Install `uv sync --locked --group ndfd --group neural` for the full test suite.
PyTorch 2.16.0 and NumPy 2.5.4 live only in the optional neural group. The Linux
source is the explicit CPU wheel index; macOS uses its Apple Silicon PyPI wheel.
All numerical imports are lazy. Tests importing torch execute in child processes
to preserve the existing Linux compactor RSS test's process memory isolation.

The wheel/source setup follows [uv's PyTorch guide](https://docs.astral.sh/uv/guides/integration/pytorch/)
and [dependency groups](https://docs.astral.sh/uv/concepts/projects/dependencies/).
Availability was checked against the [PyPI release metadata](https://pypi.org/pypi/torch/json)
and [official CPU wheel index](https://download.pytorch.org/whl/cpu/torch/).
The newest stable version had Python 3.12 wheels for both requested platforms and
passed NumPy interoperability locally; no fallback release was needed.

Eight candidates cross S/L features, hidden widths 32/(64,32), and normal/two-normal
output. Five seeds (20261217 through 20261221) use independent CPU float64 training,
one thread per process, deterministic algorithms, four station embedding dimensions,
SiLU activations and full-batch AdamW (learning rate .01, betas .9/.999, epsilon
1e-8, weight decay 1e-4, gradient norm cap 10). Means correct the mean of NDFD and
NBS TXN; scales are .1 + softplus, with softmax mixture weights. The seed CDFs are
averaged, preserving all component spreads and between-seed uncertainty.
Computed ensemble weights close the unit simplex exactly; invalid input weights
raise. CDF probabilities are never clipped.

Every fit uses earlier target dates from 2020-09-30 whose final CLI labels are
visible at the quarter's first target-day decision (D-1 18Z). Historical predictors
and rolling errors use each historical row's own D-1 18Z cutoff. Rolling errors
require 30 eligible earlier errors, using the last 10/30 visible final labels.
Forecast selection and final-label semantics reuse existing accessors and helpers.

Stage one holds out the last ceil(15% of distinct dates) across all stations.
It fits scaling on the other dates and chooses the best epoch with a 400-epoch
maximum, patience 30 and minimum improvement 1e-5 F. At least 90 fitting and 15
monitoring dates are required. Stage two restarts the same seed's initialization,
recomputes scaling using every visible fitting date, and trains exactly the chosen
epoch count (at least one). Stage two has no monitor or early stopping. Only its
weights predict. Reports retain every seed's best epoch and whether stage one
reached 400; the limit is never increased.

Scaling and loss give dates equal weight, averaging stations within each date.
Stage two deliberately includes stage one's monitoring dates, recovering the most
recent season without using them to select a second epoch count. Constant feature
columns have scale one, explicitly rather than a numerical divide-by-zero fill.
Eligible overnight slots are Eastern/Central 06/09/12Z, Mountain/Pacific 09/12Z.
The fixed L tensor masks the structurally ineligible 06Z slot to zero and excludes
it from scaling; missing eligible values reject the row. S has five weather fields;
L additionally includes all supplied percentiles, XND, overnight TMP, seasonality,
coordinates and rolling errors. Seasonality uses the current year's 365/366-day
length. Each missing input or insufficient history has an explicit ledger reason.

Training uses the continuous [normal-mixture CRPS formula](https://scoringrules.readthedocs.io/en/latest/generated/scoringrules.crps_mixnorm.html),
from [Grimit et al. (2006)](https://doi.org/10.1256/qj.05.235).
Evaluation retains the existing integer-high CDF integrator and tolerance, with
cdf(x)=G(floor(x)+.5) and explicit componentwise omitted-tail bounds. These are
different objectives because settlement highs are integer-valued.

Validation is 2021-05-01 through 2024-10-23, with the first fit on 2021-04-01.
Selection uses the identical intersection for all eight candidates and Baseline 2,
at least four stations per date, then date means. Ablations cannot alter the winner.
A candidate must strictly beat Baseline 2 to unlock the fixed test interval.
Otherwise the test remains untouched and the negative validation result is final.

Conditional test scoring requires a committed config and unchanged production
source. An exclusive main-root registry prevents a second test scoring even under
another output path. Every successful distribution freezes before scoring-label
lookups. Frozen Baseline 2 scores pair only on identical captured observations.
Primary inference uses circular seven-date blocks, 10,000 resamples, seed 20261217.
Per-station CRPS/Holm, market Brier and seven-city blends are exploratory. The new
panel adapter includes NYC without changing the old experiment's NYC exclusions.
Market comparisons reuse existing collected/candle validity and scoring loops.

Run from the worktree, passing the main root explicitly:

```sh
uv run --locked --group neural python -m kwb.eval.neural pilot --root /absolute/main --output /absolute/main/state/phase3-neural/pilot --workers 2
uv run --locked --group neural python -m kwb.eval.neural select --root /absolute/main --output /absolute/main/state/phase3-neural/validation --workers 2
```

Independent one-thread seed workers return identical artifacts to serial training.
All task environments, caches, checkpoints and reports share the four-billion-byte
new-disk budget and ten-billion-byte minimum free-space guard. Data and raw inputs
are read-only; nothing is downloaded from weather or Kalshi providers or deleted.


## Frozen experiment and reporting recovery

The original one-time test froze 5,473 successful predictions, then crashed while
assembling its report because CLI-label and paired-comparison ledgers shared the
same keyword. No result had been produced or seen. The selected L-32-normal model
and its forecasts, features, training, configuration and dependency bytes remain
unchanged from pre-test commit `79aceda4a889b1fa50be0ed9b1a6c5b4a0c4b6c7`.

Recovery is restricted to the original claim and the same checksummed prediction
file. It refuses changed forecasts/config/dependencies or existing result files,
creates its own exclusive claim, and uses the original claim time for all scoring
reads. It cannot refit, predict or write predictions. Before recovery, the entire
finalize path is rehearsed on seven-city Baseline 2 frozen predictions, including
market comparisons, blending, JSON publication and checksum verification.

The validation CRPS margin (1.3058 versus 1.3156) is the best of eight candidates,
so it is likely optimistic. The ablations without rolling errors (1.2866) and
without the station embedding (1.3030) scored better than the selected model on
validation. They are leads for later work on unseen dates, not results from this
frozen test or grounds to switch the selected model. Every comparison with the
market is exploratory.

The guarded recovery completed once on code commit
`3af78af13981a724af27b59500dca1dae2911067`, after green CI and the complete successful
Baseline 2 rehearsal. The 5,473 predictions retain SHA-256
`a67cfaa0ce8a12defc6590eb079874ffb18d78eb53b196b424a57e489ca51c7a`.
All scoring reads used the original claim time, 2026-12-17T22:49:30.450634+00:00.

On 5,452 common station-days across 782 dates, date-balanced test CRPS was
**1.298673255** for neural and **1.341102083** for Baseline 2. Neural minus Baseline 2
was **-0.042428829 F**, with a 95% circular seven-date bootstrap interval of
**[-0.059189989, -0.026643973]** (10,000 resamples, seed 20261217): neural beats
Baseline 2 under the preregistered primary rule.

Exploratory seven-city blending chose neural weight 0.49 and uniform-control weight
0. On 347 evaluation dates, blend minus market Brier was +0.002334610, with 95%
interval [+0.001092098, +0.003534666]: blending made prices worse. This is forecasting
skill against Baseline 2, with no trading claim. Full per-station intervals, Holm
adjustments, reliability, seasonal spread, quarterly errors and the NBM 5.0 split
are in `state/phase3-neural/report.md`.
