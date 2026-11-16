"""The bank transactions and skattekonto rows a verifikat was booked from (port of
src/lib/core/bookkeeping/journal-entry-transactions.ts, ported early by bookkeeping.api.02 for GET
/bookkeeping/journal-entries/{id}/transactions)."""

from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class LinkedTransactionRef(TypedDict):
  kind: Literal["bank", "skattekonto"]
  id: str
  # ISO date of the händelse (transactions.date / transaktionsdatum).
  date: str
  description: str
  # Signed in the händelse's own convention: positive = money in.
  amount: float
  # None for skattekonto rows (always SEK).
  currency: str | None


_BANK = "SELECT id::text, date::text, description, amount, currency FROM transactions WHERE company_id = :c AND {where} ORDER BY id"


def _bank_ref(row: Any) -> LinkedTransactionRef:
  return {"kind": "bank", "id": row[0], "date": row[1], "description": row[2], "amount": float(row[3]), "currency": row[4]}


async def get_journal_entry_linked_transactions(session: AsyncSession, company_id: UUID | str, journal_entry_id: str) -> list[LinkedTransactionRef]:
  """Every bank transaction and skattekonto row anchored to the verifikat, newest first: the four bank-side anchors
  is_transaction_booked() consults (transactions.journal_entry_id, transaction_voucher_links, invoice_payments,
  supplier_invoice_payments) plus skattekonto_transactions.journal_entry_id. Company-scoped: a foreign id resolves
  to an empty list."""
  params = {"c": str(company_id), "je": journal_entry_id}
  bank: dict[str, LinkedTransactionRef] = {}
  # 1. The 1:1 pointer (categorize, match-invoice, manual link).
  for row in await session.execute(text(_BANK.format(where="journal_entry_id = :je")), params):
    bank[row[0]] = _bank_ref(row)

  # 2-4. Indirect anchors: the pointer stays NULL, the link lives in a junction or payment row.
  indirect: dict[str, None] = {}
  for sql in (
    "SELECT transaction_id::text FROM transaction_voucher_links WHERE company_id = :c AND journal_entry_id = :je ORDER BY id",
    "SELECT transaction_id::text FROM invoice_payments WHERE journal_entry_id = :je AND transaction_id IS NOT NULL ORDER BY id",
    "SELECT transaction_id::text FROM supplier_invoice_payments WHERE journal_entry_id = :je AND transaction_id IS NOT NULL ORDER BY id",
  ):
    for (transaction_id,) in await session.execute(text(sql), params):
      if transaction_id and transaction_id not in bank:
        indirect[transaction_id] = None

  # 5. Resolve the indirect ids, company-scoped (a payment row is not itself company-keyed).
  if indirect:
    for row in await session.execute(text(_BANK.format(where="id = ANY(CAST(:ids AS uuid[]))")), {**params, "ids": list(indirect)}):
      bank[row[0]] = _bank_ref(row)

  # 6. Skattekonto rows booked from the skattekonto sync or matched by hand.
  skattekonto: list[LinkedTransactionRef] = [
    {"kind": "skattekonto", "id": r[0], "date": r[1], "description": r[2], "amount": float(r[3]), "currency": None}
    for r in await session.execute(
      text("""
        SELECT id::text, transaktionsdatum::text, transaktionstext, belopp_skatteverket FROM skattekonto_transactions
         WHERE company_id = :c AND journal_entry_id = :je ORDER BY id
      """),
      params,
    )
  ]

  refs = [*bank.values(), *skattekonto]
  if len(refs) < 2:
    return refs
  # Date descending, then the description in Swedish order (localeCompare(..., 'sv'): Postgres' ICU sv-SE collation).
  ranks = [
    int(r[0]) - 1
    for r in await session.execute(
      text('SELECT i FROM unnest(CAST(:d AS text[])) WITH ORDINALITY AS t(d, i) ORDER BY d COLLATE "sv-SE-x-icu", i'),
      {"d": [ref["description"] for ref in refs]},
    )
  ]
  position = {index: rank for rank, index in enumerate(ranks)}
  order = sorted(range(len(refs)), key=lambda i: position[i])
  order.sort(key=lambda i: refs[i]["date"], reverse=True)
  return [refs[i] for i in order]
