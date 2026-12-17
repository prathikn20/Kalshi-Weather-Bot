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

## Validation scores

Full interval 2021-05-01 through 2024-10-23: 1,270 common dates. Excluded 2022-01-07 (NBM unavailable) and 2024-05-01 (NDFD older than twelve hours). No optimizer failure or all-zero-excess fit occurred.

| Candidate | Mean CRPS | Center MAE |
|---|---:|---:|
| emos-ndfd-txnmn-txn-excess-all | 1.33913612 | 1.88778543 |
| emos-ndfd-txnmn-txn-excess-365 | 1.34519467 | 1.88894503 |
| error-overnight_max-90 | 1.35985170 | 1.89618497 |
| error-overnight_max-365 | 1.37627890 | 1.92868466 |
| emos-ndfd-txnmn-txn-all | 1.41151539 | 1.97112141 |
| emos-ndfd-txnmn-txn-365 | 1.41958245 | 1.97702865 |
| error-txn-90 | 1.43180245 | 1.97645992 |
| error-txn-365 | 1.46038162 | 2.03065190 |
| baseline1 | 1.56187287 | 2.15672038 |
| emos-txnmn-all | 1.62113108 | 2.27423964 |
| emos-txnmn-365 | 1.62438715 | 2.27678467 |
| error-p50-90 | 1.66294423 | 2.29662238 |
| raw-txnmn-all | 1.68858038 | 2.33858268 |
| error-p50-365 | 1.74367952 | 2.40381220 |

Selected all-history EMOS with NDFD, TXNMN, TXN and excess. Config was committed as **8a55263dd8577c87fb77e7cf19ddf20e344bedec** after every implementation check, mutation proof and exact default-loader replay, before the one test run.

## Completed test results

The single test run used config commit `8a55263dd8577c87fb77e7cf19ddf20e344bedec`. All 782 target dates produced predictions, frozen before label checks. There were 778 CLI-scored days: 2025-06-02/03 had missing CLI highs; 2025-06-18 and 2025-11-13 had nonfinal/missing highs. No fit failed and no all-zero-excess fit occurred.

Test integer-CDF CRPS: **1.33898106**; center MAE: **1.88568239 F**; observation-minus-center bias: **-0.23958039 F**. The raw TXNMN center MAE was 2.30205656 F, with observation-minus-raw-center bias 0.29948586 F. The maximum omitted-tail error bound was 5.65355e-22 F; finite-interval integration tolerance remains 0.001 F.

| Season | Scored errors | Standardized error sample SD |
|---|---:|---:|
| DJF | 194 | 1.14454798 |
| JJA | 181 | 1.08408375 |
| MAM | 184 | 1.28054309 |
| SON | 219 | 0.99308029 |

### a. Paired CRPS against Baseline 1

777 common original CLI-scored days: Baseline 2 **1.34011225**, Baseline 1 **1.44184590**; mean difference (B2 minus B1) **-0.10173364**, 95% interval **[-0.16785455, -0.03459100]**. Verdict: **Baseline 2 beats Baseline 1**.

Baseline 1's frozen score report had no 2026-12-14 CLI score at its original label cutoff; that date is excluded from pairing even though Baseline 2 now has a label. Its original frozen prediction remains available for market scoring. The other four paired exclusions match Baseline 2's missing/nonfinal-label ledger. Baseline 1 was not refit or rescored.

### b and c. Market comparisons

| Cohort | Days | Metric | Baseline 2 | Market | B2 minus market | 95% interval | Verdict |
|---|---:|---|---:|---:|---:|---|---|
| b collected | 51 | BRIER | 0.12151732 | 0.09378501 | 0.02773230 | [0.01243532, 0.04255265] | the market beats the model |
| b collected | 51 | RPS | 0.11103722 | 0.06892065 | 0.04211657 | [0.01439539, 0.06860044] | the market beats the model |
| c candle history | 710 | BRIER | 0.12229320 | 0.11163157 | 0.01066162 | [0.00788231, 0.01359003] | the market beats the model |
| c candle history | 710 | RPS | 0.11890382 | 0.09730283 | 0.02160099 | [0.01675569, 0.02659095] | the market beats the model |
| c before 2026-10-07 | 641 | BRIER | 0.12248367 | 0.11356394 | 0.00891973 | [0.00632612, 0.01165256] | the market beats the model |
| c before 2026-10-07 | 641 | RPS | 0.12047524 | 0.10059636 | 0.01987889 | [0.01501378, 0.02478954] | the market beats the model |

Brier is primary and RPS secondary. Collected and candle cohorts are never pooled. The collected comparison uses PR 31's 51 originally scored dates and has no additional Baseline 2 exclusions. The original broader 69-date report ledger remains in phase2-finish (15 no collected quotes, two missing bracket quotes, one stale quote). Candle exclusions remain six markets opened after the decision, five dates with no recent event activity and 61 with spread above 0.10. The precollection summary carries the existing history ledger unchanged.

Fresh candle gates passed: A matched 306/306 bracket-days; B matched 7,403/7,442 eligible old-candle snapshots (99.475947%). No gate, validity, cohort, score or market verdict code changed.

### d. Paired Brier against Baseline 1

| Cohort | Days | Baseline 2 | Baseline 1 | B2 minus B1 | 95% interval | Verdict |
|---|---:|---:|---:|---:|---|---|
| before_collected | 641 | 0.12248367 | 0.12635001 | -0.00386634 | [-0.00691688, -0.00077124] | Baseline 2 beats Baseline 1 |
| candles | 710 | 0.12229320 | 0.12625775 | -0.00396456 | [-0.00684052, -0.00107884] | Baseline 2 beats Baseline 1 |
| collected | 51 | 0.12151732 | 0.12366502 | -0.00214770 | [-0.00948339, 0.00546044] | not distinguishable |

Every interval uses the shared moving-block bootstrap: seven scored-day circular blocks, 10,000 resamples, seed 20261215 and percentile 95% bounds. For a and d, means/intervals are unchanged and only verdict names are translated. These are the second model's results on a previously inspected test period; quarters below are descriptive and do not establish subgroup effects or select another model. Later claims need fresh dates after 2026-12-14.

### Reliability tables

Bins are left-inclusive and right-exclusive except the last includes 1. Each entry is count / mean forecast probability / observed frequency; empty bins have undefined means. These are the existing fixed bins and probability scores.

#### b collected

| Probability bin | Baseline 2: count / mean / observed | Market: count / mean / observed |
|---|---|---|
| [0, 0.05) | 113 / 0.01120958 / 0.03539823 | 159 / 0.01421682 / 0.00628931 |
| [0.05, 0.1) | 32 / 0.07227327 / 0.06250000 | 20 / 0.07692211 / 0.10000000 |
| [0.1, 0.2) | 36 / 0.14585604 / 0.16666667 | 29 / 0.15156231 / 0.17241379 |
| [0.2, 0.3) | 50 / 0.24825719 / 0.22000000 | 20 / 0.24497135 / 0.20000000 |
| [0.3, 0.4) | 56 / 0.35936414 / 0.41071429 | 21 / 0.34259986 / 0.42857143 |
| [0.4, 0.5) | 8 / 0.47593077 / 0.25000000 | 21 / 0.44651025 / 0.42857143 |
| [0.5, 0.6) | 11 / 0.52955071 / 0.27272727 | 23 / 0.53647843 / 0.43478261 |
| [0.6, 0.7) | 0 / undefined / undefined | 9 / 0.64480415 / 0.88888889 |
| [0.7, 0.8) | 0 / undefined / undefined | 3 / 0.78068333 / 0.66666667 |
| [0.8, 0.9) | 0 / undefined / undefined | 1 / 0.85074627 / 1.00000000 |
| [0.9, 1] | 0 / undefined / undefined | 0 / undefined / undefined |
#### c candle history

| Probability bin | Baseline 2: count / mean / observed | Market: count / mean / observed |
|---|---|---|
| [0, 0.05) | 1290 / 0.01609883 / 0.02403101 | 1498 / 0.02422560 / 0.01335113 |
| [0.05, 0.1) | 481 / 0.07408836 / 0.07692308 | 520 / 0.07184932 / 0.07307692 |
| [0.1, 0.2) | 768 / 0.14833648 / 0.16145833 | 673 / 0.14821439 / 0.14561664 |
| [0.2, 0.3) | 809 / 0.25218163 / 0.23980222 | 590 / 0.25214923 / 0.23728814 |
| [0.3, 0.4) | 791 / 0.34887134 / 0.35145386 | 597 / 0.34701041 / 0.36348409 |
| [0.4, 0.5) | 70 / 0.43025777 / 0.38571429 | 296 / 0.43541318 / 0.47972973 |
| [0.5, 0.6) | 38 / 0.53445863 / 0.28947368 | 54 / 0.53753432 / 0.51851852 |
| [0.6, 0.7) | 8 / 0.65463003 / 0.62500000 | 18 / 0.63950071 / 0.88888889 |
| [0.7, 0.8) | 3 / 0.72337380 / 0.66666667 | 8 / 0.75614643 / 0.87500000 |
| [0.8, 0.9) | 1 / 0.89427530 / 0.00000000 | 6 / 0.86625382 / 0.66666667 |
| [0.9, 1] | 1 / 0.97252047 / 1.00000000 | 0 / undefined / undefined |
#### c before 2026-10-07

| Probability bin | Baseline 2: count / mean / observed | Market: count / mean / observed |
|---|---|---|
| [0, 0.05) | 1134 / 0.01672602 / 0.02380952 | 1283 / 0.02578187 / 0.01480904 |
| [0.05, 0.1) | 438 / 0.07418126 / 0.07990868 | 493 / 0.07165316 / 0.07099391 |
| [0.1, 0.2) | 723 / 0.14838600 / 0.16044260 | 635 / 0.14770166 / 0.14488189 |
| [0.2, 0.3) | 740 / 0.25267695 / 0.24054054 | 559 / 0.25247904 / 0.23971377 |
| [0.3, 0.4) | 717 / 0.34783900 / 0.34170153 | 571 / 0.34715045 / 0.35901926 |
| [0.4, 0.5) | 59 / 0.42291773 / 0.40677966 | 265 / 0.43403159 / 0.48301887 |
| [0.5, 0.6) | 23 / 0.53727210 / 0.34782609 | 24 / 0.53667633 / 0.58333333 |
| [0.6, 0.7) | 8 / 0.65463003 / 0.62500000 | 8 / 0.63572939 / 0.87500000 |
| [0.7, 0.8) | 2 / 0.73174012 / 1.00000000 | 4 / 0.74601043 / 1.00000000 |
| [0.8, 0.9) | 1 / 0.89427530 / 0.00000000 | 4 / 0.86978240 / 0.75000000 |
| [0.9, 1] | 1 / 0.97252047 / 1.00000000 | 0 / undefined / undefined |

### Calendar quarters: description only

Paired CRPS means:

| Quarter | Days | Baseline 2 | Baseline 1 |
|---|---:|---:|---:|
| 2024-Q4 | 69 | 1.38912950 | 1.27242650 |
| 2025-Q1 | 90 | 1.44139018 | 1.59747598 |
| 2025-Q2 | 88 | 1.43325457 | 1.66613522 |
| 2025-Q3 | 92 | 0.92394659 | 1.10839482 |
| 2025-Q4 | 91 | 0.98446919 | 1.22502890 |
| 2026-Q1 | 90 | 1.74148843 | 1.89643882 |
| 2026-Q2 | 91 | 1.58400816 | 1.55555255 |
| 2026-Q3 | 92 | 1.43575233 | 1.32099621 |
| 2026-Q4 | 74 | 1.10821716 | 1.28253670 |

Market Brier/RPS means, reported separately for each cohort:

| Cohort / quarter | Days | B2 Brier | Market Brier | B2 RPS | Market RPS |
|---|---:|---:|---:|---:|---:|
| collected / 2026-Q4 | 51 | 0.12151732 | 0.09378501 | 0.11103722 | 0.06892065 |
| candles / 2024-Q4 | 52 | 0.13209188 | 0.12535728 | 0.12989488 | 0.11038950 |
| candles / 2025-Q1 | 68 | 0.12030860 | 0.10833373 | 0.10861639 | 0.09145901 |
| candles / 2025-Q2 | 83 | 0.13277433 | 0.12728316 | 0.14343539 | 0.12752640 |
| candles / 2025-Q3 | 83 | 0.10948451 | 0.11066883 | 0.08165845 | 0.08606800 |
| candles / 2025-Q4 | 78 | 0.11637044 | 0.10821410 | 0.10019904 | 0.08453907 |
| candles / 2026-Q1 | 88 | 0.12627074 | 0.12065110 | 0.14461660 | 0.11975667 |
| candles / 2026-Q2 | 91 | 0.12699838 | 0.11528379 | 0.13949666 | 0.10732899 |
| candles / 2026-Q3 | 92 | 0.11875575 | 0.09871085 | 0.11516960 | 0.08180215 |
| candles / 2026-Q4 | 75 | 0.11999762 | 0.09323879 | 0.10355848 | 0.06629112 |

Paired Brier means by quarter:

| Cohort / quarter | Days | Baseline 2 | Baseline 1 |
|---|---:|---:|---:|
| before_collected / 2024-Q4 | 52 | 0.13209188 | 0.12564029 |
| before_collected / 2025-Q1 | 68 | 0.12030860 | 0.13002542 |
| before_collected / 2025-Q2 | 83 | 0.13277433 | 0.13634271 |
| before_collected / 2025-Q3 | 83 | 0.10948451 | 0.11960216 |
| before_collected / 2025-Q4 | 78 | 0.11637044 | 0.12861714 |
| before_collected / 2026-Q1 | 88 | 0.12627074 | 0.13408770 |
| before_collected / 2026-Q2 | 91 | 0.12699838 | 0.12385434 |
| before_collected / 2026-Q3 | 92 | 0.11875575 | 0.11514180 |
| before_collected / 2026-Q4 | 6 | 0.11394756 | 0.11271033 |
| candles / 2024-Q4 | 52 | 0.13209188 | 0.12564029 |
| candles / 2025-Q1 | 68 | 0.12030860 | 0.13002542 |
| candles / 2025-Q2 | 83 | 0.13277433 | 0.13634271 |
| candles / 2025-Q3 | 83 | 0.10948451 | 0.11960216 |
| candles / 2025-Q4 | 78 | 0.11637044 | 0.12861714 |
| candles / 2026-Q1 | 88 | 0.12627074 | 0.13408770 |
| candles / 2026-Q2 | 91 | 0.12699838 | 0.12385434 |
| candles / 2026-Q3 | 92 | 0.11875575 | 0.11514180 |
| candles / 2026-Q4 | 75 | 0.11999762 | 0.12438551 |
| collected / 2026-Q4 | 51 | 0.12151732 | 0.12366502 |

## Validation-only EMOS diagnostic

| Candidate | excess = 0 count | CRPS | excess > 0 count | CRPS |
|---|---:|---:|---:|---:|
| emos-ndfd-txnmn-txn-365 | 1219 | 1.33291029 | 51 | 3.49121704 |
| emos-ndfd-txnmn-txn-all | 1219 | 1.32389317 | 51 | 3.50585820 |
| emos-ndfd-txnmn-txn-excess-365 | 1219 | 1.32239766 | 51 | 1.89008775 |
| emos-ndfd-txnmn-txn-excess-all | 1219 | 1.31965475 | 51 | 1.80477910 |
| emos-txnmn-365 | 1219 | 1.54951787 | 51 | 3.41390990 |
| emos-txnmn-all | 1219 | 1.55088689 | 51 | 3.30010503 |

## Verification

All 935 tests passed in 49.88 seconds; Ruff lint and format passed. Twenty-nine deliberate production mutations failed and their restored tests passed, plus a separate eager-import mutation in a plain environment without ndfd. Baseline 1 default-loader replay matched every original report field except run_time, including all daily scores and ledgers: collected 51 days, candle history 710, precollection 641. NumPy and SciPy were absent while every kwb module imported in the separate environment.

Full per-day predictions/scores, all target and training ledgers, frozen hashes, validation seasonal standardized-error tables and mutation transcripts remain under state/phase3-baseline2/ in the main checkout. No source or model configuration changed after test scoring.
