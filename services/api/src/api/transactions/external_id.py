"""Transaction titles and external ids (port of src/lib/transactions/external-id.ts, in part: FALLBACK_DESCRIPTION,
ported early by banking.api.04 for the Enable Banking convert_transaction; amount_to_ore and
build_stable_external_ids, ported early by banking.api.05 for the Enable Banking sync). The rest of the file lands
with banking.api.08."""

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.common.js_json import js_number, js_to_number
from api.money import js_math_round

FALLBACK_DESCRIPTION = "Okänd transaktion"
"""Swedish-first placeholder for transactions a bank/import source gives no usable title. Centralized so every import
path and the tests agree."""


def _js_number_of(amount: Any) -> float:
  """`Number(amount)` for the amounts the callers pass: a JS number (float/int, or the Decimal a converted bank row
  carries, which holds the double's digits), or a PostgREST numeric string."""
  if isinstance(amount, bool):
    return 1.0 if amount else 0.0
  if isinstance(amount, str):
    return js_to_number(amount)
  if isinstance(amount, Decimal):
    return float(amount)
  return float(amount)


def amount_to_ore(amount: float | int | Decimal | str) -> float:
  """amountToOre: `Math.round(Number(amount) * 100)`, in doubles as the TS computed it (never toFixed, never Decimal
  rounding), so `1234.5` and `"1234.50"` collapse to the same 123450. The result is a JS number (may be -0 or NaN)."""
  return js_math_round(_js_number_of(amount) * 100)


def _ore_text(ore: float) -> str:
  """`${ore}`: the integral double as JS prints it (-0 prints as "0", NaN as "NaN")."""
  if math.isnan(ore):
    return "NaN"
  if math.isinf(ore):
    return "Infinity" if ore > 0 else "-Infinity"
  return js_number(ore)


def build_stable_external_ids(prefix: str, account_scope: str, txns: Sequence[Mapping[str, Any]]) -> list[str]:
  """buildStableExternalIds: `{prefix}_{accountScope}_{date}_{öre}_{n}` per transaction (`{date, amount}` items, in
  provider order), `n` the occurrence index of that date+öre within the batch. THE FORMAT IS A STORED KEY
  (transactions.external_id, deduplicated byte for byte): never change it without a backfill."""
  occurrences: dict[str, int] = {}
  ids: list[str] = []
  for tx in txns:
    fingerprint = f"{tx['date']}_{_ore_text(amount_to_ore(tx['amount']))}"
    n = occurrences.get(fingerprint, 0)
    occurrences[fingerprint] = n + 1
    ids.append(f"{prefix}_{account_scope}_{fingerprint}_{n}")
  return ids
