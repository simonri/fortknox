"""ROT/RUT payout matching: suggest the open begäran om utbetalning that an income bank row from Skatteverket settles
(port of src/lib/invoices/rot-rut-payout-matching.ts).

Why the payout REQUEST and not the invoice: under fakturamodellen the customer pays their share (settles the invoice,
remaining_amount is stored net of the deduction) and Skatteverket's share sits on BAS 1513 until the agency pays out one
lump sum per begäran, which may cover several invoices. The invoice is therefore already `paid` when the SKV money
lands and can never be a match candidate; the request is the thing that still has an outstanding balance.

Confidence ladder (mirrors supplier-invoice-matching.ts):
  exact amount + Skatteverket named in description/merchant   -> 0.95
  exact amount only                                            -> 0.85
Two open requests with the same amount are ambiguous: no suggestion. There is no fuzzy amount pass on purpose:
Skatteverket pays exactly the decided sum, so a near-miss is not this request.

Rows are mappings with the TS's snake_case keys; numeric columns may arrive as strings or Decimals.
"""

import re
from collections.abc import Mapping
from typing import Any, Literal

from api.money import round_ore, to_double

# Statuses that can still absorb a payout. `paid` is included on purpose: the PATCH lifecycle records Skatteverkets
# beslut as `paid` BEFORE the money is booked, so a voucher-less `paid` request is exactly the one waiting for its bank
# row. Settled means "has a settlement voucher", never a status alone.
OPEN_ROT_RUT_PAYOUT_STATUSES: tuple[str, ...] = ("generated", "submitted", "paid", "partially_paid")

type RotRutPayoutMatchTargetState = Literal["matchable", "settled", "not_open"]

# JS's \b is ASCII-only.
_SKATTEVERKET_PATTERN = re.compile(r"skatteverket|\bskv\b", re.IGNORECASE | re.ASCII)


def expected_rot_rut_payout_amount(request: Mapping[str, Any]) -> Any:
  """The amount Skatteverket is expected to pay: the beslut when recorded, else the request."""
  raw = request.get("decided_total")
  if raw is None:
    raw = request.get("requested_total")
  return round_ore(to_double(raw))


def get_rot_rut_payout_match_target_state(request: Mapping[str, Any] | None) -> RotRutPayoutMatchTargetState:
  """Can this request still absorb a payout? Mirrors the settle service's guard: no settlement voucher yet and not
  cancelled/rejected. A voucher-less `paid` (beslut recorded via PATCH, money not yet booked) is matchable."""
  if not request:
    return "not_open"
  if request.get("settlement_journal_entry_id"):
    return "settled"
  if request.get("status") not in OPEN_ROT_RUT_PAYOUT_STATUSES:
    return "not_open"
  return "matchable"


def is_matchable_rot_rut_payout_request(request: Mapping[str, Any] | None) -> bool:
  return get_rot_rut_payout_match_target_state(request) == "matchable"


def mentions_skatteverket(transaction: Mapping[str, Any]) -> bool:
  """Does the bank row name Skatteverket? Used both to boost confidence and, in the dialog, to explain why the
  suggestion fired."""
  return bool(_SKATTEVERKET_PATTERN.search(transaction.get("description") or "") or _SKATTEVERKET_PATTERN.search(transaction.get("merchant_name") or ""))


def is_sek_income(transaction: Mapping[str, Any]) -> bool:
  """Skatteverket pays in kronor only (a NULL currency on a legacy bank row means SEK, transactions.currency DEFAULT
  'SEK'), and only income rows can be its payout."""
  if (transaction.get("currency") or "SEK").upper() != "SEK":
    return False
  amount = transaction.get("amount")
  return amount is not None and to_double(amount) > 0


def find_rot_rut_payout_match[T: Mapping[str, Any]](transaction: Mapping[str, Any], open_requests: list[T]) -> dict[str, Any] | None:
  """The open payout request an income transaction settles, as {request, confidence, matchMethod}, or None. Pure: the
  caller loads the open requests once per import batch."""
  if not open_requests:
    return None
  if not is_sek_income(transaction):
    return None

  tx_amount = round_ore(to_double(transaction["amount"]))
  hits = [
    request
    for request in open_requests
    if is_matchable_rot_rut_payout_request(request) and abs(to_double(expected_rot_rut_payout_amount(request)) - to_double(tx_amount)) < 0.005
  ]
  # Ambiguous: the amount alone cannot pick between two begäran. Never guess.
  if len(hits) != 1:
    return None

  named = mentions_skatteverket(transaction)
  return {"request": hits[0], "confidence": 0.95 if named else 0.85, "matchMethod": "amount_skatteverket" if named else "amount"}
