"""Writing the Bankgirot split of a bank row, bank_transaction_parts (port of src/lib/transactions/parts-store.ts).

The parts always mirror the bank's latest word for the row: a store replaces whatever the row had, so a re-read that brings a
changed split never leaves stale parts behind. Not a journal write: the parts are räkenskapsinformation beside the row and book
nothing.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.money import round_ore

_DELETE = text("DELETE FROM bank_transaction_parts WHERE company_id = CAST(:c AS uuid) AND transaction_id = CAST(:t AS uuid)")
_INSERT = text("""
  INSERT INTO bank_transaction_parts (
    company_id, transaction_id, seq, amount, currency, counterparty_name, counterparty_org_number, counterparty_account,
    reference, invoice_numbers, message, provider_part_id, suggested_invoice_id, suggested_supplier_invoice_id, suggestion_reason)
  VALUES (
    CAST(:c AS uuid), CAST(:t AS uuid), :seq, :amount, :currency, :counterparty_name, :counterparty_org_number, :counterparty_account,
    :reference, CAST(:invoice_numbers AS text[]), :message, :provider_part_id, CAST(:suggested_invoice_id AS uuid),
    CAST(:suggested_supplier_invoice_id AS uuid), :suggestion_reason)
""")
_NO_SUGGESTION = {"suggested_invoice_id": None, "suggested_supplier_invoice_id": None, "suggestion_reason": None}


async def store_transaction_parts(
  session: AsyncSession,
  company_id: UUID | str,
  transaction_id: UUID | str,
  parts: Sequence[Mapping[str, Any]],
  suggestions: Sequence[Mapping[str, Any]] | None = None,
) -> None:
  """Replace the row's parts with `parts`; `suggestions` is one per part, in their order. Raises on a refused delete or insert:
  the caller decides whether that fails anything (ingest does not)."""
  keys = {"c": str(company_id), "t": str(transaction_id)}
  try:
    async with session.begin_nested():
      await session.execute(_DELETE, keys)
  except DBAPIError as err:
    raise RuntimeError(f"bank_transaction_parts delete refused: {error_message(err)}") from err
  if not parts:
    return
  rows = []
  for index, part in enumerate(parts):
    suggestion = suggestions[index] if suggestions else _NO_SUGGESTION
    rows.append(
      {
        **keys,
        "seq": index + 1,
        "amount": round_ore(part["amount"]),
        "currency": (part.get("currency") or "SEK").upper(),
        **{k: part.get(k) for k in ("counterparty_name", "counterparty_org_number", "counterparty_account", "reference", "message", "provider_part_id")},
        "invoice_numbers": list(part.get("invoice_numbers") or []),
        **{k: suggestion[k] for k in _NO_SUGGESTION},
      }
    )
  try:
    async with session.begin_nested():
      await session.execute(_INSERT, rows)
  except DBAPIError as err:
    raise RuntimeError(f"bank_transaction_parts insert refused: {error_message(err)}") from err
