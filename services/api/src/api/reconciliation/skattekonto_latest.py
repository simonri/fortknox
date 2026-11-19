"""src/lib/reconciliation/skattekonto-latest.ts: the skattekonto reconciliation summary persisted at every sync, so cheap
readers (the Hem notice, the attention resource) can say "the skattekonto does not agree with the ledger by X" without
recomputing the bridge on every render. Written by the skatteverket sync, read from extension_data (extension_id
'skatteverket') by core.

The summary lives in jsonb. Money is Decimal (EXECUTOR): its amounts are typed Decimal, and a JSON number read from the
row (int or float) becomes the Decimal of its shortest digits (as_amount, the value JS printed), so the TS's double
compare `Math.abs(x) > tol` keeps its outcome: shortest-digit Decimals order as their doubles do."""

from decimal import Decimal
from typing import TypedDict

from api.money import from_double

SKATTEKONTO_EXTENSION_ID = "skatteverket"

SKATTEKONTO_RECONCILIATION_LATEST_KEY = "skattekonto_reconciliation_latest"
"""extension_data key under which the sync stores the latest summary."""

SKATTEKONTO_DRIFT_TOLERANCE_KEY = "skattekonto_drift_tolerance"
"""extension_data key of the user's drift tolerance (SEK); mirrors the extension's setting."""

DEFAULT_SKATTEKONTO_TOLERANCE_SEK = Decimal(1)
"""Default tolerance when none is configured; mirrors the extension's DEFAULT_TOLERANCE_SEK."""


def as_amount(value: int | float | Decimal) -> Decimal:
  """A persisted JSON number as Decimal: a float by its shortest round-trip digits (NaN and the infinities kept)."""
  if isinstance(value, Decimal):
    return value
  if isinstance(value, bool):
    raise TypeError("a bool is not an amount")
  if isinstance(value, int):
    return Decimal(value)
  return from_double(value)


class SkattekontoLatestCounts(TypedDict):
  proposed: int
  unmatched_external: int
  unmatched_ledger: int


class SkattekontoReconciliationLatest(TypedDict):
  as_of: str
  """ISO timestamp of the saldo snapshot the summary was computed against."""
  computed_at: str
  """ISO timestamp the summary was computed (the sync run)."""
  external_balance: Decimal | None
  ledger_balance: Decimal | None
  unexplained_difference: Decimal | None
  counts: SkattekontoLatestCounts


def skattekonto_unexplained_from(
  latest: SkattekontoReconciliationLatest | None, tolerance: int | float | Decimal = DEFAULT_SKATTEKONTO_TOLERANCE_SEK
) -> Decimal | None:
  """skattekontoUnexplainedFrom: the unexplained amount worth surfacing, or None when the skattekonto agrees with the
  ledger (within tolerance), the summary is missing, or the outside balance is unknown. A tolerance that is not a
  finite positive number falls back to the default."""
  if not latest or latest.get("unexplained_difference") is None or latest.get("external_balance") is None:
    return None
  unexplained = as_amount(latest["unexplained_difference"])
  tol = as_amount(tolerance)
  # Number.isFinite(tol) && tol > 0: NaN and the infinities fall back.
  if not (tol.is_finite() and tol > 0):
    tol = DEFAULT_SKATTEKONTO_TOLERANCE_SEK
  # NaN > tol is false in JS (a Decimal NaN would raise on the compare).
  return unexplained if not unexplained.is_nan() and abs(unexplained) > tol else None
