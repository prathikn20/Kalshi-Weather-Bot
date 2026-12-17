# Real multi-station NBM survey excerpts

These twelve byte-exact cards and following header boundaries come from the retained
2023-02-15 13Z NBP and 17Z NBS full objects in state/phase3-input-survey/responses.
The original bytes and HTTP headers remain in the survey archive. The full-file
SHA-256, exact excerpt range, original ETag/LastModified and slice SHA-256 are retained.
The survey ledger did not record original client request/receipt timestamps.
Those fields are explicitly null, with original_client_receipt_missing=true;
no filesystem timestamp or HTTP Date is substituted. Availability still derives
from the original object's LastModified plus five minutes. This metadata does not
enter any model feature. No new download was needed to create these fixtures.
