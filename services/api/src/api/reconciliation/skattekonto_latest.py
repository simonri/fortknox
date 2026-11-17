"""src/lib/reconciliation/skattekonto-latest.ts: the skattekonto reconciliation summary persisted at every sync, so cheap
readers (the Hem notice, the attention resource) can say "the skattekonto does not agree with the ledger by X" without
recomputing the bridge on every render. Written by the skatteverket sync, read from extension_data (extension_id
'skatteverket') by core.

The summary lives in jsonb, so its numbers reach Python as JSON numbers (int or float) or, read with a Decimal parser,
as Decimal; the function hands the stored value back as it came."""

import math
from decimal import Decimal
from typing import TypedDict

SKATTEKONTO_EXTENSION_ID = "skatteverket"

SKATTEKONTO_RECONCILIATION_LATEST_KEY = "skattekonto_reconciliation_latest"
"""extension_data key under which the sync stores the latest summary."""

SKATTEKONTO_DRIFT_TOLERANCE_KEY = "skattekonto_drift_tolerance"
"""extension_data key of the user's drift tolerance (SEK); mirrors the extension's setting."""

DEFAULT_SKATTEKONTO_TOLERANCE_SEK = 1
"""Default tolerance when none is configured; mirrors the extension's DEFAULT_TOLERANCE_SEK."""

type Amount = int | float | Decimal


class SkattekontoLatestCounts(TypedDict):
  proposed: int
  unmatched_external: int
  unmatched_ledger: int


class SkattekontoReconciliationLatest(TypedDict):
  as_of: str
  """ISO timestamp of the saldo snapshot the summary was computed against."""
  computed_at: str
  """ISO timestamp the summary was computed (the sync run)."""
  external_balance: Amount | None
  ledger_balance: Amount | None
  unexplained_difference: Amount | None
  counts: SkattekontoLatestCounts


def _is_finite(value: Amount) -> bool:
  """Number.isFinite on a number: false for NaN and the infinities."""
  return value.is_finite() if isinstance(value, Decimal) else math.isfinite(value)


def skattekonto_unexplained_from(
  latest: SkattekontoReconciliationLatest | None, tolerance: Amount = DEFAULT_SKATTEKONTO_TOLERANCE_SEK
) -> Amount | None:
  """skattekontoUnexplainedFrom: the unexplained amount worth surfacing, or None when the skattekonto agrees with the
  ledger (within tolerance), the summary is missing, or the outside balance is unknown. A tolerance that is not a
  finite positive number falls back to the default."""
  if not latest or latest.get("unexplained_difference") is None or latest.get("external_balance") is None:
    return None
  unexplained = latest["unexplained_difference"]
  assert unexplained is not None
  tol = tolerance if _is_finite(tolerance) and tolerance > 0 else DEFAULT_SKATTEKONTO_TOLERANCE_SEK
  return unexplained if abs(unexplained) > tol else None
