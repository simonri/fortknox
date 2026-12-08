"""The judge of the verifikat list's Belopp sorts, outside their SQL (tests/pg/shown-amount-order.ts): the amount each
verifikat shows, from the helper the list renders the Belopp column with (voucher_display_amount), and the order a page
of ids must come in when sorted by it with the list's other keys.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.bookkeeping.voucher_display_amount import voucher_display_amount
from api.tests.fixtures.pg import as_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ENTRY_LINES = text(
  """
  SELECT je.id, je.source_type, l.id AS line_id, l.account_number, l.debit_amount, l.credit_amount
    FROM public.journal_entries je
    LEFT JOIN public.journal_entry_lines l ON l.journal_entry_id = je.id
   WHERE je.company_id = :company_id
  """
)
CASH_LEDGERS = text("SELECT ledger_account FROM public.cash_accounts WHERE company_id = :company_id AND ledger_account IS NOT NULL")

# The list RPCs' order tokens over the verifikat and its shown amount.
COLUMN = {
  "entry_date": "je.entry_date",
  "voucher_series": "je.voucher_series",
  "voucher_number": "je.voucher_number",
  "description": "je.description",
  "display_amount": "x.amount",
  "id": "je.id",
}


async def shown_amounts(session: AsyncSession, user_id: UUID, company_id: UUID) -> dict[str, Decimal]:
  """Every verifikat's shown amount for a company, read as its member the way the list reads it."""
  async with as_user(session, user_id, company_id):
    entries: dict[str, dict[str, Any]] = {}
    for row in (await session.execute(ENTRY_LINES, {"company_id": company_id})).mappings():
      entry = entries.setdefault(str(row["id"]), {"source_type": row["source_type"], "lines": []})
      if row["line_id"] is not None:
        entry["lines"].append({"account_number": row["account_number"], "debit_amount": row["debit_amount"], "credit_amount": row["credit_amount"]})
    money_ledgers = set((await session.execute(CASH_LEDGERS, {"company_id": company_id})).scalars())
  return {entry_id: voucher_display_amount(entry, money_ledgers).amount for entry_id, entry in entries.items()}


async def order_by_shown_amount(session: AsyncSession, ids: Sequence[str], amounts: Mapping[str, Decimal], tokens: Sequence[str]) -> list[str]:
  """The ids in the order `ORDER BY <tokens>, id` gives them, with the amount each one shows: what a list RPC's pages,
  read one after the other, must add up to. Postgres orders them, so text sorts by the database's collation as the
  RPC's does."""
  order_by: list[str] = []
  for token in [*tokens, "id.asc"]:
    column, _, direction = token.partition(".")
    if column not in COLUMN or direction not in ("asc", "desc"):
      raise ValueError(f"unknown order token {token}")
    order_by.append(f"{COLUMN[column]} {direction.upper()}")
  values: list[Decimal] = []
  for entry_id in ids:
    if entry_id not in amounts:
      raise ValueError(f"no shown amount for {entry_id}")
    values.append(amounts[entry_id])
  rows = await session.execute(
    text(
      f"""
      SELECT je.id
        FROM unnest(CAST(:ids AS uuid[]), CAST(:amounts AS numeric[])) AS x(id, amount)
        JOIN public.journal_entries je ON je.id = x.id
       ORDER BY {", ".join(order_by)}
      """
    ),
    {"ids": [UUID(entry_id) for entry_id in ids], "amounts": values},
  )
  return [str(entry_id) for entry_id in rows.scalars()]
