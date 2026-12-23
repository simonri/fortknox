"""Replace a template booking's rate-based VAT line with the underlag's moms (port of
lib/bookkeeping/vat-amount-override.ts).

A clean 25 % receipt gives the same figure either way; one with dricks, mixed rates or öresavrundning does not, and the
document is the truth: the deduction (ML 2023:200 13 kap.) is of the VAT amount the invoice states (17 kap. 24 §
p.11). Same rules and bounds as
build_mapping_result_from_category's vat_amount_override: only on a rate-based treatment, positive, at most the 25 %
share of the gross. vat_amount is in the transaction's currency and the line is SEK, scaled by the same ratio the gross
resolved at. The arithmetic is the TS's doubles; the replaced amounts leave as Decimal, as the MappingResult carries
them.
"""

import math
import re
from collections.abc import Mapping
from typing import Any

from api.accounts import service as currency
from api.bookkeeping.category_mapping import _js_string
from api.bookkeeping.gross_split import max_vat_in_gross, vat_within_gross_ceiling
from api.bookkeeping.vat_entries import get_vat_rate
from api.common.js_error import is_number
from api.common.js_json import js_number
from api.money import from_double, round_ore_double, to_double

_OUTPUT_VAT = re.compile(r"^26[123]")


def apply_vat_amount_override(result: Mapping[str, Any], transaction: Mapping[str, Any], treatment: str | None, vat_amount: Any) -> dict[str, Any]:
  """applyVatAmountOverride: a copy of `result` whose rate-based VAT line carries the underlag's moms. Raises
  RuntimeError (the TS's Error) for a treatment without a rate, a non-positive or impossible amount, or a booking
  with no rate-based VAT line to replace."""
  if not treatment or treatment == "reverse_charge" or get_vat_rate(treatment) <= 0:
    raise RuntimeError(
      f'vat_amount cannot be combined with vat_treatment "{treatment or "none"}": '
      + "it only overrides a rate-based VAT line (standard_25, reduced_12, reduced_6)."
    )
  if not is_number(vat_amount) or not math.isfinite(to_double(vat_amount)) or to_double(vat_amount) <= 0:
    raise RuntimeError(f"vat_amount must be a positive number, got {_js_string(vat_amount)}.")
  override = to_double(vat_amount)
  amount = to_double(transaction["amount"])
  abs_amount = abs(amount)
  max_vat = max_vat_in_gross(abs_amount)
  if not vat_within_gross_ceiling(override, abs_amount):
    raise RuntimeError(
      f"vat_amount {js_number(override)} exceeds the maximum possible Swedish VAT on {js_number(abs_amount)} ({js_number(max_vat)} at 25%). "
      + "Check the underlag: the override must be the document's actual moms."
    )
  abs_sek = abs(
    to_double(currency.resolve_sek_amount(transaction["amount"], transaction.get("amount_sek"), transaction.get("currency"), transaction.get("exchange_rate")))
  )
  sek_vat = round_ore_double(override * (abs_sek / abs_amount))
  is_expense = amount < 0
  vat_lines = list(result.get("vat_lines") or [])
  idx = -1
  for i, line in enumerate(vat_lines):
    account = line["account_number"]
    if is_expense:
      hit = account.startswith("264") and to_double(line["debit_amount"]) > 0
    else:
      hit = _OUTPUT_VAT.search(account) is not None and to_double(line["credit_amount"]) > 0
    if hit:
      idx = i
      break
  if idx < 0:
    raise RuntimeError("vat_amount needs a rate-based VAT line to replace, and this booking has none.")
  vat_lines[idx] = {
    **vat_lines[idx],
    "debit_amount": from_double(sek_vat if is_expense else 0.0),
    "credit_amount": from_double(0.0 if is_expense else sek_vat),
    "description": "Ingående moms (enligt underlag)" if is_expense else "Utgående moms (enligt underlag)",
  }
  return {**result, "vat_lines": vat_lines}
