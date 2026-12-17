# Baseline 2

Baseline 2 selects one of thirteen predeclared NBM candidates by integer-high
CRPS on common validation dates, 2021-05-01 through 2024-10-23. Baseline 1 is
scored on those same dates as a fixed comparator. If Baseline 1 is strictly lower
than every new candidate, selection stops before producing a test config.

Six error models combine three centers (NBP P50, NBS TXN, or the larger of NBS
TXN and overnight TMP) with trailing 90/365-calendar-day normal errors. They use
the sample mean and sample SD of at least thirty errors. The one raw candidate
uses NBP TXNMN and max(TXNSD,1). Six EMOS candidates combine the three approved
input sets with trailing 365 days or all earlier usable days, requiring at least
180 training days. Overnight is the maximum of D06/D09/D12Z NBS TMP; excess is
the positive part of overnight minus NBS TXN.

Every historical feature uses the cycle visible at its own D-1 18Z decision.
Training labels are final CLI highs visible at the prediction's current cutoff.
A missing historical feature drops that day only for candidates requiring it.
Missing target features produce no prediction, never another model or a reduced
input set. Printed NBM versions and missing-version flags are metadata only.

EMOS fits mean = a + sum(b_i*x_i) and SD = exp(c+d*log(max(TXNSD,1))). Each
prediction starts again from minimum-norm least squares for the mean, residual
sample SD for the spread, and d=0. Features are centered/scaled within that fit
to improve numerical conditioning, and coefficients are returned in the original
units. An all-zero excess column keeps coefficient zero and is counted without
excluding data or adding a ledger reason.

The optimizer is SciPy 1.18.0 L-BFGS-B with analytic gradients, ftol=1e-12,
gtol=1e-7, maxiter=2000 and maxls=50. Nonconvergence/nonfinite objectives raise a
ledgered NoPrediction; results are never substituted or carried over from another
day. The accepted objective may not exceed the least-squares start by more than
1e-10. Canonical training order and fixed numerical conventions make refits
repeatable. Numerical commands use one BLAS thread.

Training minimizes the closed-form continuous Gaussian CRPS from
[Gneiting et al. (2005)](https://journals.ametsoc.org/abstract/journals/mwre/133/5/mwr2904.1.xml).
Selection and reporting use the existing CDF integrator on integer settlement
highs, with cdf(x)=G(floor(x)+0.5). Keeping these distinct preserves the approved
training objective and the existing evaluation metric. Tail bounds and the
0.001-degree finite-interval integration tolerance are retained.

SciPy is pinned only in the ndfd dependency group. NumPy/SciPy imports occur inside
fitting functions, so importing any kwb module does not require that group. A
separate environment synced without ndfd proves all source modules import while
both packages are absent.

The selected config is committed before the single test scoring command. That
command verifies the exact committed bytes, uses the full fixed 2024-10-24 through
2026-12-14 interval, and creates an exclusive started marker. Every successful
prediction is frozen before inspecting its scoring label, including dates without
CLI labels. Predictions/reports are hash-pinned and made read-only. The model is
not changed after test results.

The collected and candle comparisons call the existing comparison entrypoints,
with an optional distribution loader defaulting to FittedHigh.from_dict. Their
cohorts, validity rules, candle gates, scoring and market verdicts are unchanged.
A default-loader replay must reproduce every published Baseline 1 score, ledger
row and report value except run timestamps before the Baseline 2 config commit.
Original reports are never overwritten.

Model/model CRPS and Brier differences reuse the existing bootstrap means and
intervals, translating only the verdict labels to the two baseline names. Market
Brier is primary, RPS secondary. Seven-scored-day circular blocks, 10,000 resamples,
seed 20261215 and the 95% interval are unchanged. Collected and candle cohorts
remain separate; candle targets before 2026-10-07 are also reported separately.
Quarter means describe results and do not select models or add subgroup claims.

References: [SciPy optimizer](https://docs.scipy.org/doc/scipy/reference/optimize.minimize-lbfgsb.html),
[least squares](https://docs.scipy.org/doc/scipy/reference/generated/scipy.linalg.lstsq.html),
[version and Python requirements](https://pypi.org/project/scipy/1.18.0/).

Paired CRPS reuses Baseline 1's original frozen CLI scores on the intersection of
CLI-scored days. The two captured observations must agree, and score-report hashes
are checked. A date whose CLI label was unavailable at Baseline 1's original run
is ledgered for paired CRPS; its successful frozen prediction remains available
for Brier/RPS comparisons against settled market outcomes. This keeps each model's
original test scoring intact.
