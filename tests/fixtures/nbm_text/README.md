These six lossless byte-range fixtures are sliced from the survey's cached full
S3 responses, with 400 bytes of context on either side of KNYC. Object key, size,
ETag and LastModified are original response metadata. The survey did not retain
client receipt timestamps: requested_at/received_at are explicitly synthetic
2026-12-16 test values, not evidence of actual receipt. Headers describe the
original full response; fixtures test parsing, not the live HTTP range validator.
No temperature cells or card whitespace were changed.

The versionless/ and additional/ fixtures are exact trimmed excerpts from this
backfill's archived range responses, including neighboring-card header context.
Their requested_at/received_at are actual recorded client timestamps. Headers
retain the original larger range-response metadata; the fixture's range_start and
range_end identify the smaller excerpt. They exercise parsing; live HTTP metadata
validation is tested separately. additional/ covers V4.0 NBS and the 07Z NBP
layout, whose target-day high occupies a different column than in the 13Z card.
