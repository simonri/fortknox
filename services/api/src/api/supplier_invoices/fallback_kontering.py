"""Skeleton kontering for a matched transaction the engine has no proposal for (port of
src/extensions/general/invoice-inbox/lib/fallback-kontering.ts, ported early by purchasing.api.02 for POST
/extensions/ext/invoice-inbox/items/{id}/suggest-booking).

The transaction's SEK amount against the settlement account, the counter-account left blank for the user to pick, no
VAT split. A foreign row with no honest kronor figure (resolve_sek_amount_or_null) gets no lines: prefilling the raw
foreign number would relabel 100 EUR as 100 kr.
"""

from collections.abc import Mapping
from typing import Any

from api.currency.currency_utils import resolve_sek_amount_or_null
from api.money import round_ore, to_double


def build_fallback_kontering_lines(tx: Mapping[str, Any], settlement_account: str) -> list[dict[str, Any]]:
  sek = resolve_sek_amount_or_null(tx["amount"], tx.get("amount_sek"), tx.get("currency"), tx.get("exchange_rate"))
  if sek is None:
    return []

  total = to_double(round_ore(abs(sek)))
  if total <= 0:
    return []

  cost_line: dict[str, Any] = {"account_number": "", "debit_amount": 0, "credit_amount": 0, "description": ""}
  settlement_line: dict[str, Any] = {"account_number": settlement_account, "debit_amount": 0, "credit_amount": 0, "description": ""}

  if sek < 0:
    # Money left the account: debit the (unknown) cost side, credit the bank.
    cost_line["debit_amount"] = total
    settlement_line["credit_amount"] = total
    return [cost_line, settlement_line]
  # Money came in (refund, credit note payout): debit the bank instead.
  settlement_line["debit_amount"] = total
  cost_line["credit_amount"] = total
  return [settlement_line, cost_line]
