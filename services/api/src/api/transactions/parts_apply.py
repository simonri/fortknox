"""Applying a Bankgirot split to a bank row, shared by the Open Payments ingest and the BG Max import (port of
src/lib/transactions/parts-apply.ts)."""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.composition.open_invoices import OPEN_INVOICES
from api.common.js_json import to_js_value
from api.invoices.match_log import log_match_event
from api.money import to_double
from api.transactions.part_suggestions import BANKGIRO_SPLIT_CONFIDENCE, BANKGIRO_SPLIT_METHOD, PartSuggestion, split_is_complete
from api.transactions.parts_store import store_transaction_parts


class ApplySplitResult(TypedDict):
  suggestions: list[PartSuggestion] | None
  """One per part, in the parts' order; None when the row got no suggestions."""
  complete: bool
  """True when the split explains the whole row and the row was marked."""


_ROW = "WHERE id = CAST(:t AS uuid) AND company_id = CAST(:c AS uuid)"


async def apply_transaction_split(session: AsyncSession, input_: Mapping[str, Any]) -> ApplySplitResult:
  """applyTransactionSplit: store the parts beside the row, replacing what it had, and suggest the open invoice behind each. A
  split that explains the whole row marks it `bankgiro_split` and clears the single-invoice hints it contradicts; one that no
  longer does takes that marker off. Raises on a refused write.

  `input_`: {companyId, userId, tx: {id, amount, potential_journal_entry_id?, potential_match_method?}, parts, pools:
  {customerInvoices, supplierInvoices, excludeInvoiceIds?} | None}. `pools` is None for a row a person already decided (booked,
  linked, ignored), whose parts are stored without suggestions."""
  tx: Mapping[str, Any] = input_["tx"]
  parts: Sequence[Mapping[str, Any]] = input_["parts"]
  pools: Mapping[str, Any] | None = input_["pools"]
  keys = {"t": str(tx["id"]), "c": str(input_["companyId"])}
  amount = to_double(tx["amount"])
  suggestions: list[PartSuggestion] | None = None
  if pools is not None:
    suggestions = OPEN_INVOICES.suggest_split_parts(
      {
        "parentAmount": tx["amount"],
        "parts": parts,
        "customerInvoices": pools["customerInvoices"] if amount > 0 else [],
        "supplierInvoices": pools["supplierInvoices"] if amount < 0 else [],
        "excludeInvoiceIds": pools.get("excludeInvoiceIds"),
      }
    )
  await store_transaction_parts(session, input_["companyId"], tx["id"], parts, suggestions)
  if suggestions is None:
    return {"suggestions": None, "complete": False}

  # A voucher suggestion (potential_journal_entry_id) owns the method and confidence columns: the split never writes over it.
  marker = not tx.get("potential_journal_entry_id")
  if not split_is_complete(tx["amount"], parts, suggestions):
    if marker and tx.get("potential_match_method") == BANKGIRO_SPLIT_METHOD:
      # The split no longer explains the row (an invoice closed another way, the bank changed the parts): the parts stay.
      async with session.begin_nested():
        await session.execute(text(f"UPDATE transactions SET potential_match_method = NULL, potential_match_confidence = NULL {_ROW}"), keys)
    return {"suggestions": suggestions, "complete": False}

  marking = "potential_match_method = :method, potential_match_confidence = :confidence, " if marker else ""
  marked = {"method": BANKGIRO_SPLIT_METHOD, "confidence": BANKGIRO_SPLIT_CONFIDENCE} if marker else {}
  async with session.begin_nested():
    await session.execute(
      text(f"UPDATE transactions SET {marking}potential_invoice_id = NULL, potential_supplier_invoice_id = NULL {_ROW}"), {**keys, **marked}
    )
  allocations = [
    {
      "seq": s["seq"],
      "amount": to_js_value(abs(parts[index]["amount"])),
      **({"invoice_id": s["suggested_invoice_id"]} if s["suggested_invoice_id"] else {}),
      **({"supplier_invoice_id": s["suggested_supplier_invoice_id"]} if s["suggested_supplier_invoice_id"] else {}),
    }
    for index, s in enumerate(suggestions)
  ]
  await log_match_event(
    session,
    input_["userId"],
    tx["id"],
    "auto_suggested",
    {"matchConfidence": BANKGIRO_SPLIT_CONFIDENCE, "matchMethod": BANKGIRO_SPLIT_METHOD, "newState": {"allocations": allocations}},
  )
  return {"suggestions": suggestions, "complete": True}
