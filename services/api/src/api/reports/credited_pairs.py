"""A kreditfaktura set against the invoice it credits (port of src/lib/reports/credited-pairs.ts; crm#1537 follow-up).

Kreditera books the credit note's own verifikat (Cr 1510) and moves the original to 'credited'; 1510 carries both and they
net. Listed one by one, a fully credited invoice read as an open, overdue claim beside a negative row. Read as a pair, the
credit note's open credit is applied to its original's open amount first: a pair that nets to zero leaves neither row
open, a partial credit leaves the rest on the original, and a credit above what the original still carries stays on the
credit note, owed back. The sum of the two rows never changes, so neither do the ledger's totals.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.ledger_line_amount import document_currency
from api.currency.currency_utils import is_kronor_currency
from api.money import round_ore

_ZERO = Decimal(0)


class CreditedPairs(NamedTuple):
  outstanding: dict[str, Decimal]
  settled_by_credit: set[str]


async def fetch_credited_invoice_ids(session: AsyncSession, company_id: UUID | str, credit_note_ids: Sequence[str]) -> dict[str, str]:
  """fetchCreditedInvoiceIds: the invoice each credit note credits (invoices.credited_invoice_id) by credit note id. A
  failed read answers none: the rows are then listed unpaired and the ledger's figures are the same either way."""
  if not credit_note_ids:
    return {}
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("""
          SELECT id, credited_invoice_id FROM invoices
          WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND credited_invoice_id IS NOT NULL
        """),
        {"c": str(company_id), "ids": list(credit_note_ids)},
      )
      return {str(row.id): str(row.credited_invoice_id) for row in rows}
  except SQLAlchemyError:
    return {}


def _same_conversion(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
  """Two rows convert to kronor the same way: the same currency, and for a foreign one the same rate. Only then does
  moving an amount between them leave the SEK totals as they were."""
  if document_currency(a.get("currency")) != document_currency(b.get("currency")):
    return False
  return is_kronor_currency(a.get("currency")) or (a.get("exchange_rate") or 0) == (b.get("exchange_rate") or 0)


def net_credited_pairs(rows: Sequence[Mapping[str, Any]], outstanding: Mapping[str, Decimal], credited_invoice_of: Mapping[str, str]) -> CreditedPairs:
  """netCreditedPairs: each row's open amount (in its own currency) with its credit notes applied to the originals they
  credit, and the ids the pairing brought to zero (settled by credit, not open)."""
  net = dict(outstanding)
  settled_by_credit: set[str] = set()
  by_id = {row["id"]: row for row in rows}
  for note in rows:
    original_id = credited_invoice_of.get(note["id"])
    original = by_id.get(original_id) if original_id else None
    if original_id is None or original is None or not _same_conversion(original, note):
      continue
    owed = net.get(original_id, _ZERO)
    credit = net.get(note["id"], _ZERO)
    if not (owed > 0 and credit < 0):
      continue
    applied = min(owed, -credit)
    for row_id, left in ((original_id, round_ore(owed - applied)), (note["id"], round_ore(credit + applied))):
      net[row_id] = left
      if left == 0:
        settled_by_credit.add(row_id)
  return CreditedPairs(net, settled_by_credit)
