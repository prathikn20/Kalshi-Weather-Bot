# Frozen ten-date reference

Dates 2026-12-05 through 2026-12-14, all seven stations. Distribution fields are
unchanged copies of the original frozen Baseline 2 and neural predictions.
Feature vectors and eligibility masks were built with the unchanged historical
NeuralFeatures path over the original stored inputs, at each D−1 18Z cutoff.
`scripts/live_log_checks.py reference` creates this reference from local stores.
The immutable compact seed is published only on the log branches, not main.

Original neural predictions SHA-256:
a67cfaa0ce8a12defc6590eb079874ffb18d78eb53b196b424a57e489ca51c7a.
Original Q4 weights: state/phase3-neural/test/fits/2026-10-01.json.
The existing real NBM and CLI raw fixtures continue to exercise the unchanged
parsers; no replacement weather parser is introduced by the live path.
