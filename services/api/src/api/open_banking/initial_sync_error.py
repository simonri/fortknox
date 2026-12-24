"""The `initial_sync_error` field of the account-selection PATCH (port of src/lib/bank-sync/initial-sync-error.ts,
ported early by banking.api.03): what the inline initial backfill reports when it did not complete inside the
response. Three outcomes are codes the UI interprets; anything else is the raw message of the failure, meant for logs,
which no surface may render verbatim.
"""

from typing import Any, Literal

INITIAL_SYNC_DEFERRED = "initial_sync_deferred"
"""Another sync holds the shared lease: it imports, the backfill stands down."""
INITIAL_SYNC_TIMEOUT = "initial_sync_timeout"
"""The backfill outlived the route's 60 s race and finishes in the background."""

INITIAL_SYNC_INCOMPLETE = "initial_sync_incomplete"
"""The bank still had pages when the backfill stopped reading (PH 195): the rows it got are stored, the rest is asked for
again."""

type InitialSyncOutcome = Literal["deferred", "timeout", "incomplete", "failed"]


def classify_initial_sync_error(raw: Any) -> InitialSyncOutcome | None:
  """Classify the field for display. None when there is nothing to show (the backfill completed, or the field is
  absent or blank)."""
  if not isinstance(raw, str) or not raw.strip("\t\n\v\f\r                  　﻿"):
    return None
  if raw == INITIAL_SYNC_DEFERRED:
    return "deferred"
  if raw == INITIAL_SYNC_TIMEOUT:
    return "timeout"
  if raw == INITIAL_SYNC_INCOMPLETE:
    return "incomplete"
  return "failed"
