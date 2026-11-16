"""The bookkeeping engine (lib/bookkeeping/engine.ts), the only writer of journal_entries and journal_entry_lines
(PLAN 4.3). bookkeeping.api.05 ports it, with the commit_journal_entry service and the storno/rättelse paths; until
then the entry points the bookkeeping.api.01 routes call are typed stubs (DECISIONS 2026-11-16, bookkeeping.api.01).

Entries are the journal_entries row as PostgREST's JSON carried it, with its `lines`."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def create_journal_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: dict[str, Any]) -> dict[str, Any]:
  """createJournalEntry: draft then commit one verifikat. `input_` is CreateJournalEntryInput (fiscal_period_id,
  entry_date, description, source_type, source_id?, voucher_series?, lines: [{account_number, debit_amount,
  credit_amount, line_description?, dimensions?}]). Raises the typed bookkeeping errors (api.bookkeeping.service)."""
  raise PortStub("src/lib/bookkeeping/engine.ts:createJournalEntry")


async def reverse_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str) -> dict[str, Any]:
  """reverseEntry: post the storno (mirror) of a posted verifikat, mark the original reversed and reset the booked
  state of the bank transaction linked to it. Returns the storno entry."""
  raise PortStub("src/lib/bookkeeping/engine.ts:reverseEntry")
