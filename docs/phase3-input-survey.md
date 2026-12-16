# Phase 3 input survey

Start bulk input work with NBM core/qmd temperature fields, using NBS/NBP station cards to verify the mapping; add HRRR hourly profiles next and GEFS members afterward. These sources contain uncertainty or overnight evolution that a single NDFD daytime MaxT value cannot describe. This is a coverage, timing and cost recommendation. No source was fitted, selected by accuracy, or scored against CLI labels or market prices.

The decision is 18:00 UTC on D-1; KNYC's reference climate day is [D 05:00 UTC, (D+1) 05:00 UTC). Coverage is by target date 2020-04-16 through 2026-12-14, 2,434 dates. All dates/times below are UTC. No full forecast backfill was run, no src/ file changed, and all raw samples/metadata remain under state/phase3-input-survey.

## Evidence and limits of the census

The census lists exact daily profile keys and retains LastModified, size and ETag. It checks later same-day cycles first, then documented older cycles if the newer object was missing or not listed before the cutoff. It never replaces availability with cycle time. A delay above 24 hours is flagged as a late/archive-replacement candidate; this screen cannot distinguish a delayed initial archive copy from a re-upload. Months-long delays plainly cannot estimate operational publication.

Object absence, publication after decision, and uncertain historical availability are different outcomes. The tables count missing profile objects, not unobserved station-temperature errors. The three-year samples establish field definitions and KNYC extraction; they do not prove every field/bitmap in every historical object. The GEFS audit additionally checks every required member/period filename. The HRRR audit checks all hourly filename prefixes for each full-horizon profile; an orphaned index without its matching data object would require a backfill-time check.

[S3 ListObjectsV2](https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html) supplies at most 1,000 keys/page and lexicographic pagination. Every page is retained. The read budget includes range GETs as object-read attempts and includes LIST bodies in the 5 GB byte cap. Failed connections retain their attempt counts. Their response-body bytes are zero; unknown partial reads keep a conservative reservation.

## NBM text: NBS and NBP

KNYC is present in all inspected station cards. These are extracts from the nearest usable NBM grid point, rather than station observations or a new station-calibrated model. [MDL text-product description](https://vlab.noaa.gov/web/mdl/nbm-text-products).

NBS supplies 3-hourly TMP and daytime high guidance: legacy N/X in v3.2, TXN in v4+, and XND/TSD temperature standard deviations from v4.0. Its high is an 18-hour maximum from D 12:00 to (D+1) 06:00, printed in the 00:00 column on D+1. This misses D 05:00–12:00 and includes (D+1) 05:00–06:00 beyond the climate day. The three-hour TMP trace supplies some of the otherwise missing evolution, but its sampled maximum is not a continuous daily extreme. [v3.2 card key](https://vlab.noaa.gov/web/mdl/nbm-textcard-v3.2), [v4.0 card key](https://vlab.noaa.gov/web/mdl/nbm-textcard-v4.0).

NBP's TXNMN, TXNSD and TXNP1/2/5/7/9 are the QMD mean, SD and 10/25/50/75/90th percentiles of the same 18-hour high, again printed at 00:00. The early v3.2 NBP sample has no temperature guidance; CONUS temperature percentiles begin with v4.0. Full temperature cards are available at 01/07/13/19 cycles. At 18:00, 13 is the latest generally usable cycle; 17 cards can be empty. Current v5.0 documentation explicitly discontinues empty-cycle bulletins. [NBP definitions and cycle availability](https://vlab.noaa.gov/web/mdl/nbm-textcard-v4.1), [v5.0 changes](https://vlab.noaa.gov/web/mdl/nbm-text-products).

For this study, NBS usually chooses 17, sometimes 16 or an earlier same-day cycle after checking the actual object timestamp. NBP uses 13, with 07/01 fallbacks. First archived NBS target: 2020-05-19; first candidate listed before its decision: 2020-05-20. NBP files also start at 2020-05-19, but the first inspected usable KNYC temperature-distribution target is 2020-09-30 (the real 13 UTC September 29 v4.0 card). Earlier NBP files are not temperature inputs.

## NBM GRIB2: core and qmd

The archive begins with `grib2/blend.tHHz.master.fFFF.co.grib2`; v4+ uses separate core/qmd directories. The actual core sample's `TMAX:2 m above ground` is a 12-hour maximum, with an adjacent ensemble-standard-deviation record: the 16 UTC f032 sample covers D 12:00 to (D+1) 00:00. This lies inside the climate day and omits its first 7 and last 5 hours. It is different from the 18-hour text/QMD target. `TMP:2 m above ground` also provides instantaneous temperatures. These distinctions come from decoded GRIB duration/valid-time metadata, not just a variable name.

QMD encodes its probabilistic 18-hour high as **TMP with maximum statistical processing**, not simply a field named TMAX. The 06 UTC f048 samples cover D 12:00 to (D+1) 06:00. Percentiles, threshold probabilities, mean and SD exist. The 2021/2024 samples contain 1–99 percentiles; the 2026 v5.0 sample has 0–100 in 5-point steps. P10/P50/P90 survive both versions. The complete qmd files are large; index-directed message ranges avoid downloading unrelated distributions. [MDL download naming/specifications](https://vlab.noaa.gov/web/mdl/nbm-download), [v4.0 weather-element definitions](https://vlab.noaa.gov/web/mdl/nbm-weather-elements-v4.0), [v5.0 probabilistic fields](https://vlab.noaa.gov/documents/6609493/49238069/NBM_v5.0_Percentiles_and_Exceedances.pdf).

At 18:00, core's target-high file is usually 17 UTC, with 16/older fallbacks; one 2022 sample 17 UTC f031 file was not uploaded until 18:03, so nominal cycle 17 alone would leak. QMD's latest generally usable run is 06 UTC, arriving around 13–14 UTC; 12 UTC QMD normally arrives after 18 UTC. First core target with an archive object: 2020-05-19; first timestamp-eligible candidate: 2020-05-20. First qmd high-profile target: 2020-09-30. [MDL processing/publication timings](https://vlab.noaa.gov/documents/26605319/30417290/Description%2Bof%2BField-Selected%2BAlgorithms%2Bfor%2BNational%2BBlend%2Bof%2BModels%2B%28NBM%29%2B.pdf/b93e4661-369e-66ec-a60c-8fbffc674723?t=1692378911440).

## HRRR

Use the 12 UTC extended run when its relevant files were uploaded before 18 UTC; 06 UTC is an older full-horizon fallback. Other recent hourly cycles have only 18-hour horizons and cannot cover D's whole climate day at this decision lead. V3 extends the synoptic runs to 36 hours, which ends at D00 UTC for 12 UTC on D-1. V4 extends to 48 hours and therefore covers the whole target climate day. [EMC HRRR configuration/history](https://www.emc.ncep.noaa.gov/emc/pages/numerical_forecast_systems/hrrr.php), [version/horizon table](https://repository.library.noaa.gov/view/noaa/60380/noaa_60380_DS1.pdf).

The sampled surface files supply instantaneous `TMP:2 m above ground` in Kelvin, not an archived 2 m daily-maximum distribution. The climate-day hourly trace is f017–f040 for the 12 UTC run (D05 through (D+1)04); f041 at the end boundary is a horizon check and should not be included in a half-open day's sampled maximum. Hourly instants can miss a between-hour extreme. No ensemble spread or temperature percentiles are provided in this deterministic product. A full continuous daily high is not reconstructed by this survey.

All 2,203 profiles with the full-horizon marker have every required hourly filename prefix. The first full-horizon target is 2020-12-03; 231 earlier target dates lack that horizon. V3 f036 files do exist for all 231 earlier dates, but cover only part of D. Of those, 63 have LastModified more than 24 hours after cycle; the first plausible pre-decision V3 marker in this window is 2020-06-19. Later upload times cannot justify backdating the earlier files.

## GEFS

The 12 UTC run is generally available around 16 UTC; 18 UTC is not available at its own initialization instant. Files contain instantaneous 2 m TMP and 6-hour 2 m TMAX. Five TMAX blocks ending 06/12/18/00/06 span D00 through (D+1)06, adding 5 hours before and 1 hour after the climate day. Four blocks would instead give 06–06, a one-hour shift. Neither gives the exact 05–05 extreme. Member temperatures or maxima can supply uncertainty inputs; no distribution is fitted here.

The archived v11 sample is a 1-degree grid with 21 members (control+20). From the September 23 2020 12 UTC upgrade, the sampled 0.5-degree tier has 31 members (control+30). The registry's generic 21-member description is insufficient for this version split. [AWS GEFS registry and bucket](https://registry.opendata.aws/noaa-gefs/), [NWS v11.3-to-v12 notice](https://www.weather.gov/media/notification/pdf2/scn20-75gefs_v12_changes.pdf).

All requested nominal 12 UTC member/period files exist on all 2,434 dates. Twelve nominal dates contain late or re-uploaded member files; complete older same-day member sets resolve 11 of them. One date (2023-01-21) retains unknown historical full-ensemble availability and is explicitly ledgered rather than assigned cycle-time availability. The upgrade boundary is 12 UTC on September 23, so older 00/06 UTC fallback cycles that day still use the v11 layout and 21 members; target 2020-09-24 resolves to its 06 UTC cycle. This is separate from missing-file counts. The source is present from 2020-04-16, the requested window's first target.

## Real samples and KNYC cells

Samples are deliberately spread over years and seasons. Each GRIB sample is decoded, its time metadata inspected and its station-cell value checked for missingness; this is data inspection without an observed label or accuracy calculation. Station coordinates come from config/nws_stations.csv. Cell selection uses the native projection and half-cell containment, without interpolation. Scanning directions follow [GRIB table 3.4](https://www.nco.ncep.noaa.gov/pmb/docs/grib2/grib2_doc/grib2_table3-4.shtml). The existing NDFD-only scanning validator is unchanged; research handles these other documented grids separately. The pinned decoder is grib2io 2.8.2, using [documented metadata/I/O APIs](https://noaa-mdl.github.io/grib2io/grib2io.html).

| Product | Real sample cycle dates | KNYC evidence |
|---|---|---|
| NBS | 2020-06-15, 2023-02-15, 2026-09-15 | KNYC cards, legacy/new high fields and spread rows |
| NBP | 2020-06-15, 2023-02-15, 2026-09-15; frontier 2020-09-29 | Three seasons/years; legacy absence, modern mean/SD/percentiles; first v4.0 temperature card |
| NBM core/master | 2020-06-15, 2023-02-15, 2026-09-15 | Lambert 2.5 km, row 860/column 2011, centre 40.775816,-73.970913 |
| NBM qmd | 2021-01-15, 2024-06-15, 2026-09-15 | Same containing NBM cell;18-hour maxima and real P10/P50/P90 values |
| HRRR | 2020-06-15, 2023-02-15, 2026-09-15 | Lambert 3 km, row 698/column 1553, centre 40.788448,-73.965370 |
| GEFS | 2020-06-15, 2023-02-15, 2026-09-15 | v11 row 49/column 286; v12 row 98/column 572; both centres 41N,74W |

Exact object keys, index lines, requested byte ranges, ETags, decoded fields/point values and response bodies are retained in sample-inventory.json, sample-indices.json, grib-samples.json and requests.sqlite. The field manifest identifies 2 m levels and statistical durations, avoiding a name-only match.

## Missing profile objects by target year

These counts use the latest timestamp-eligible same-day candidate where one exists; otherwise they retain an explicit uncertain/late candidate. They are not training or scoring exclusions. NBP has separate rows for file absence and usable-temperature absence: files before the v4.0 temperature products are not usable temperature inputs.

| Source | 2020(260d) | 2021 | 2022 | 2023 | 2024(366d) | 2025 | 2026(348d) |
|---|---:|---:|---:|---:|---:|---:|---:|
| NBS | 36 | 1 | 0 | 0 | 0 | 0 | 0 |
| NBP files | 36 | 1 | 0 | 0 | 0 | 0 | 0 |
| NBP usable temperature distribution | 170 | 1 | 0 | 0 | 0 | 0 | 0 |
| NBM core | 36 | 1 | 0 | 0 | 0 | 0 | 0 |
| NBM qmd | 170 | 1 | 0 | 0 | 0 | 0 | 0 |
| HRRR | 231 | 0 | 0 | 0 | 0 | 0 | 0 |
| GEFS | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

The full date/reason ledgers are in coverage-rows.json. The first NBM bucket date is 2020-05-18 (next target May 19); the archive has additional gaps beyond that boundary. GEFS all-member file checks show zero incomplete member/period days in each year. HRRR full-horizon absence is structural before v4, not an invented missing-temperature fill.

## Publication delay estimates and re-upload flags

Medians below are LastModified minus cycle, in minutes, after censoring candidate delays above 24h. They describe the selected profile objects, not a guarantee that every product from that run arrived at the same time. A source cutoff uses the actual object timestamp.

| Source | 2020 | 2021 | 2022 | 2023 | 2024 | 2025 | 2026 |
|---|---:|---:|---:|---:|---:|---:|---:|
| NBS | 70.3 | 50.6 | 49.7 | 42.6 | 41.4 | 41.0 | 41.8 |
| NBP | 141.0 | 69.3 | 64.8 | 99.1 | 67.7 | 68.1 | 65.3 |
| NBM core | 70.2 | 70.3 | 67.7 | 44.6 | 44.6 | 46.6 | 44.6 |
| NBM qmd | 426.2 | 425.0 | 419.6 | 444.6 | 456.0 | 451.9 | 450.0 |
| HRRR | 104.7 | 104.2 | 102.9 | 105.0 | 101.9 | 99.1 | 99.1 |
| GEFS | 279.0 | 235.9 | 239.7 | 240.7 | 239.2 | 240.3 | 241.3 |

| Source | Years with >24h candidate uploads | Strong example |
|---|---|---|
| NBS | 2020, 2022, 2024, 2025 | 1.7 days after cycle |
| NBP | 2020, 2022, 2026 | 1.6 days after cycle |
| NBM core | 2020, 2022, 2023, 2024, 2025 | 1.7 days after cycle |
| NBM qmd | 2020, 2022, 2024, 2025, 2026 | 1.7 days after cycle |
| HRRR | 2020, 2022 | 323.3 days after cycle |
| GEFS | 2020, 2021 | 194.9 days after cycle |

The 1–2 day cases may be delayed ingestion or replacements; the 194.9 day GEFS, 188.3 day HRRR2020 and 323.3 day HRRR2022 examples cannot be operational publication delays. The selected-profile tables can hide an upload problem when an older eligible cycle resolves it; reupload-candidates.json retains the rejected candidates too. Full-ensemble GEFS reuploads additionally occur in 2020/2021. A future backfill needs an explicit availability/censoring and staleness policy for these cases; this research does not assign an inferred receipt to unknown rows.

## Version boundaries to retain as metadata

- NBM v3.2 is the initial regime. V4.0 starts 2020-09-29 and adds CONUS maximum/minimum temperature percentiles and spread products; v4.1 starts 2023-01-17; v4.2 starts 2024-05-15. [MDL version history](https://vlab.noaa.gov/web/mdl/nbm-versions).
- NBM v4.3 starts 2025-05-27, including a fix to 18-hour quantile-mapped extrema when some inputs are missing. [Updated v4.3 notice](https://www.weather.gov/media/notification/pdf_2025/nbm_v4.3_scn_aaa.pdf).
- NBM v5.0 starts 2026-05-05; its revised inputs include AI guidance and more probabilistic fields. The 2026-06-18 patch fixes text formatting and other processing issues; v5.0.14 on 2026-07-28 addresses anomalous temperature/dewpoint guidance, especially coastal/transition-season cases. V5.1 starts 2026-11-03 with RRFS/REFS-related input changes. [v5.0 implementation](https://vlab.noaa.gov/web/mdl/-/national-blend-of-models-nbm-upgraded-to-version-5.0-1), [June patch](https://www.weather.gov/media/notification/pdf_2026/scn26-58_Blendv5.0_bug_fix.pdf), [dated July change listing](https://www.weather.gov/notification/), [MDL current version history](https://vlab.noaa.gov/web/mdl/nbm-versions).
- HRRR v3 is the initial regime and v4 starts 2020-12-02, expanding extended runs from 36 to 48 hours and changing assimilation/physics. EMC identifies this as the last major HRRR upgrade; archive continuity is not proof that minor operational changes never occurred. [EMC HRRR history](https://www.emc.ncep.noaa.gov/emc/pages/numerical_forecast_systems/hrrr.php).
- GEFS v11.3 changes to v12.0 at 12 UTC on 2020-09-23, with FV3, 31 members and a resolution change. Later documented package boundaries include the aerosol-only v12.3.1 change on 2022-10-19 and the v12.3.20 radiation-precision fix on 2026-06-15. These are not all equivalent changes to 2 m temperature: aerosol-only notices must not be treated as a new meteorological ensemble. [v12 notice](https://www.weather.gov/media/notification/pdf2/scn20-75gefs_v12_changes.pdf), [aerosol notice](https://www.weather.gov/media/notification/pdf2/scn22-90_gefs_aerosols_v12.3_update.pdf), [radiation encoding fix](https://www.weather.gov/media/notification/pdf_2026/scn26-57_GEFS_Shortwave_radiation_fix.pdf).

These are documented major/relevant boundaries, not a claim to have reconstructed every operational patch. Preserve cycle, archive key, GRIB metadata and source version so future error analysis can separate regimes without choosing changes from this survey's nonexistent accuracy results.

## Cost for one decision per day over the requested period

Decimal GB below. Text totals use listed object sizes; range totals extrapolate the smallest/largest measured seasonal messages and are estimates. The profile count excludes absent objects and includes availability-uncertain objects whose data exist. These are prospective GET costs with the saved inventory reused; a fresh inventory adds LIST requests. At one request start/second, the stated time is a pacing floor, with transfer time and failures additional. A 100 Mbps connection needs roughly 80 seconds per GB, so 140.8 GB of text alone has a 3.13-hour transfer floor.

| Input payload | Profile days | Estimated data GB | GETs | One-request/s floor |
|---|---:|---:|---:|---:|
| NBS | 2397 | 68.89 | 2,397 | 0.67h |
| NBP | 2263 | 71.94 | 2,263 | 0.63h |
| NBM core mean+SD | 2397 | 20.22–22.37 | 4,660 | 1.29h |
| NBM qmd P10/P50/P90 | 2263 | 11.38–35.18 | 9,052 | 2.51h |
| HRRR hourly 2mTMP | 2203 | 64.64–70.22 | 105,744 | 29.37h |
| GEFS member 6hTMAX | 2434 | 49.36–82.65 | 738,340 | 205.09h |

Core uses one combined range for adjacent mean+SD messages, plus an index GET. The 134 old master days lack sidecar indexes and contribute 13.03 GB of full-file payload. The sample fetched an old master in bounded 8 MB ranges after a connection failure; chunked production downloads would add requests beyond the optimistic single-master-GET count. QMD's three percentile ranges need an index plus three GETs. HRRR uses 24 hourly 2 m-temperature messages and 24 indexes. GEFS's five windows for 21/31 members require one index and one temperature-message range per member/window; ensemble-mean/spread feature designs could cost less but would provide different information and were not substituted here.

No quoted cost authorizes a full backfill. Index bytes are small relative to fields but add some transfer; projections do not include every possible cloud/wind/humidity covariate. The complete one-file-per-day qmd alternative alone is about 2.78 TB, illustrating why byte ranges matter.

## Reproduction and caps

Use uv run --locked --group ndfd with scripts/survey_phase3_inputs.py and the replay scripts, always passing the same absolute --root under state/phase3-input-survey. Prepare samples before decoding them; metadata coverage and the ensemble/hourly-profile audits produce separate ledgers. Replays reuse cached URL/range responses. No script fits a model, reads a CLI label or computes an accuracy score. Cached files and all sample bodies remain local as requested.

Recorded S3 totals: **37,334 request attempts**, **58 object-read attempts**, **4,993,112,059 response-body bytes** including listings. Local saved provider-document/layout responses add less than 1 MB; the combined total stays below 5,000,000,000 bytes. The persistent ledger retains 27 failed connection attempts rather than hiding them or treating them as missing forecast days.

## Reproducing the evidence

Run each script with `uv run --locked --group ndfd python scripts/<name> --root /absolute/path/to/state/phase3-input-survey`. Keep that same root: it holds both the response cache and the cumulative budget.

| Script | Evidence produced |
|---|---|
| `survey_phase3_inputs.py` | Persistent request/byte/error accounting |
| `survey_phase3_coverage.py` | Exact-key daily profiles, yearly gaps and upload-delay summaries |
| `survey_phase3_prepare_samples.py` | Fixed multiyear inventories, indexes and KNYC cards |
| `survey_phase3_grib_samples.py` | Decoded fields, intervals and containing grid cells |
| `survey_phase3_gefs_coverage.py` | Nominal-cycle member/period coverage |
| `survey_phase3_gefs_fallbacks.py` | Older-cycle audit for uncertain nominal ensembles |
| `survey_phase3_hrrr_profile.py` | Full-horizon hourly filename coverage |
| `survey_phase3_costs.py` | Prospective transfer/request estimates from saved evidence |

Coverage and sample preparation precede decoding; nominal GEFS coverage precedes its fallback audit. Cost calculation uses the completed coverage and decoded samples. The scripts deliberately retain separate presence and availability ledgers. A present file can still have unknown historical availability.

The budget client reserves bytes before opening the network, using an atomic SQLite transaction shared across processes. This prevents simultaneous requests from spending the same remaining allowance. A response cache lets interrupted research resume without charging successful objects twice; failed attempts remain counted.

Four full-sentence tests cover refusal of object attempt 501, listing-inclusive byte accounting, explicit unknown availability for late reuploads, and cache reuse. Each production safeguard was temporarily broken, its test failed, and the restored test passed; transcripts remain under `state/phase3-input-survey/proofs/`. Research samples remain under state as requested.

## Backfill order and draft planning lines

| Source | Coverage | Availability trust | Fit to 05–05 climate day | Spread | Cost/rank |
|---|---|---|---|---|---|
| NBM core/qmd ranges | Core from May 2020; qmd from Sep 2020, with ledgered gaps | Mostly measurable upload timing; censor/review late replacements | Core 12h subset; qmd 18h with 7h omitted/1h extra | Core SD, QMD quantiles/mean/SD | First bulk temperature input; roughly 32–58 GB for the illustrated pair+three quantiles |
| NBM NBS/NBP text | KNYC present; NBS from May 2020; temperature NBP from Sep 2020 | Field-bearing 13 UTC NBP and timestamp-checked NBS cycles | 18-hour high plus 3h temperature trace | XND/TSD and five NBP percentiles after version gates | First-pass reference/cross-check; full paired text costs 140.8 GB and mostly overlaps grid information |
| HRRR | Full horizon from Dec 2020; partial earlier forecasts exist | Typical 1.6–1.8h delay; early reuploads need censoring | Hourly trace spans target day; instantaneous values miss between-hour maxima | No deterministic-product spread | Next independent evolution input; roughly 65–70 GB and 29.37h pacing floor |
| GEFS | Every nominal member/period file present across whole period | 12 late/reuploaded nominal dates; 11 older-cycle resolutions, 1 unknown | Six-hour extrema cannot isolate 05–05 exactly | 21/31 raw members | Last full-member backfill; roughly 49–83 GB and 8.55-day pacing floor |

Recommended order: extract NBM core/qmd in bulk, checking KNYC semantics against the already sampled NBS/NBP cards; then add HRRR's nighttime/daytime evolution; then evaluate the cost of GEFS members. Text can be the simple station-facing reference during the first pass, without paying for a second complete representation of the same temperature guidance. This ranking uses coverage, timing, window fit, spread and cost, and makes no claim that a source improves accuracy.

Draft only; do not append these to docs/decisions.md or docs/plan.md in this research PR:

- Decision draft: Phase 3 input backfills should start with NBM core/qmd temperature information and HRRR hourly evolution, retaining source versions and exact validity windows; NBP/NBS station cards provide a documented cross-check, and GEFS members follow after their acquisition cost is justified.
- Decision draft: Source availability must use timestamp-eligible objects with explicit uncertain/re-upload ledgers; a cycle label is never an availability timestamp. New-source staleness and climate-window translation need an implementation plan before model use.
- Plan draft: Begin Phase 3 with bounded, point-in-time input acquisition and field/window verification before changing model complexity; keep the existing Baseline 1 configuration and frozen comparisons unchanged.
