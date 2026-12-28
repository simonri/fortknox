"""Port of tests/pg/mark-entry-as-opening-balance.pg.test.ts (18 cases).

- mark_entry_as_opening_balance (api.sie.service, written by api.bookkeeping.journal_rpc through the engine), as the
  signed-in caller, and its guards;
- the enforce_journal_entry_immutability carve-out: gnubok.allow_source_type_retag lets manual/import ->
  opening_balance through, and nothing else;
- block_transaction_link_to_opening_balance: a bank transaction never links to an opening balance entry.
"""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.common.db import sanctioned
from api.sie.service import mark_entry_as_opening_balance
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_cash_account,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IMMUTABLE = r"(?i)Committed entries are immutable"
OPENING_BALANCE_LINK = r"(?i)opening balance entry"
# A realistic bank-account IB.
IB_LINES = (Line("1930", debit_amount=5000), Line("2099", credit_amount=5000))


async def _posted(
  session: AsyncSession, seeded: Seeded, source_type: str = "manual", *, entry_date: date = date(2026, 1, 1), lines: Sequence[Line] = IB_LINES
) -> UUID:
  return await insert_posted_journal_entry(
    session, seeded, voucher_number=1, source_type=source_type, entry_date=entry_date, description="Ingående balanser 2026", lines=lines
  )


async def _mark(session: AsyncSession, seeded: Seeded, entry_id: UUID) -> dict[str, Any]:
  async with as_user(session, seeded.user_id):
    return await mark_entry_as_opening_balance(session, seeded.company_id, entry_id)


async def _source_type(session: AsyncSession, entry_id: UUID) -> str:
  return await scalar(session, "SELECT source_type FROM journal_entries WHERE id = :id", id=entry_id)


async def _refuses(session: AsyncSession, seeded: Seeded, entry_id: UUID, message: str) -> None:
  before = await _source_type(session, entry_id)
  with pytest.raises(RpcError, match=message):
    await _mark(session, seeded, entry_id)
  assert await _source_type(session, entry_id) == before


async def _company_as(session: AsyncSession, role: str) -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, role)
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))


class TestMarkEntryAsOpeningBalance:
  async def test_retags_a_manual_bank_account_ib_and_writes_an_audit_row(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded)
    assert await _mark(session, seeded, entry_id) == {
      "retagged": True,
      "entry_id": str(entry_id),
      "previous_source_type": "manual",
      "voucher_series": "A",
      "voucher_number": 1,
    }
    assert await _source_type(session, entry_id) == "opening_balance"
    assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id) == "posted"
    audit = await session.execute(
      text("""
        SELECT user_id, company_id, actor_id, action, description FROM audit_log
         WHERE table_name = 'journal_entries' AND record_id = :id AND description LIKE '%-> opening_balance%'
      """),
      {"id": entry_id},
    )
    assert audit.one() == (
      seeded.user_id,
      seeded.company_id,
      seeded.user_id,
      "UPDATE",
      f"Re-tagged source_type manual -> opening_balance (mark_entry_as_opening_balance RPC, caller: {seeded.user_id})",
    )
    # The permission ends with the call.
    async with refused(session, IMMUTABLE):
      await session.execute(text("UPDATE journal_entries SET source_type = 'manual' WHERE id = :id"), {"id": entry_id})

  async def test_retags_an_import_sourced_ib_as_an_admin(self, session: AsyncSession) -> None:
    seeded = await _company_as(session, "admin")
    entry_id = await _posted(session, seeded, "import")
    assert (await _mark(session, seeded, entry_id))["previous_source_type"] == "import"
    assert await _source_type(session, entry_id) == "opening_balance"

  async def test_refuses_callers_who_are_not_owner_or_admin(self, session: AsyncSession) -> None:
    seeded = await _company_as(session, "viewer")
    await _refuses(session, seeded, await _posted(session, seeded), "(?i)owners and admins")

  async def test_refuses_an_entry_that_does_not_touch_a_bank_or_cash_account(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded, lines=(Line("1510", debit_amount=5000), Line("2440", credit_amount=5000)))
    await _refuses(session, seeded, entry_id, "(?i)bank/cash account")

  async def test_refuses_an_entry_whose_source_type_is_not_manual_or_import(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _refuses(session, seeded, await _posted(session, seeded, "supplier_invoice_registered"), "(?i)manual/import")

  async def test_refuses_an_entry_with_a_linked_bank_transaction(self, session: AsyncSession) -> None:
    """Half an own-account transfer shows up as unmatched on the OTHER account, where "Märk som IB" is offered: re-tagging
    it would strand the linked transaction against an excluded entry."""
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded, lines=(Line("1930", debit_amount=2500), Line("1940", credit_amount=2500)))
    cash_account_id = await insert_cash_account(session, seeded.company_id, "1940")
    await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-2500, cash_account_id=cash_account_id, journal_entry_id=entry_id)
    await _refuses(session, seeded, entry_id, "(?i)linked bank transactions")

  async def test_refuses_a_mid_year_entry(self, session: AsyncSession) -> None:
    """A dated rättelse is a movement, never an IB (20261006121003)."""
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded, entry_date=date(2026, 9, 21))
    await _refuses(session, seeded, entry_id, r"first day of its fiscal period .*\(entry date 2026-09-21, period start 2026-01-01\)")

  async def test_accepts_the_first_day_of_a_broken_fiscal_year(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    company_id = await insert_company(session, owner)
    await insert_company_member(session, company_id, owner)
    period_id = await insert_fiscal_period(session, owner, company_id, period_start=date(2025, 7, 1), period_end=date(2026, 6, 30), name="2025/2026")
    seeded = Seeded(owner, company_id, period_id)
    entry_id = await _posted(session, seeded, entry_date=date(2025, 7, 1))
    assert (await _mark(session, seeded, entry_id))["retagged"] is True

  async def test_refuses_an_entry_linked_only_through_transaction_voucher_links(self, session: AsyncSession) -> None:
    """A 1:N slice."""
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded)
    cash_account_id = await insert_cash_account(session, seeded.company_id, "1930")
    transaction_id = await insert_transaction(
      session, seeded.company_id, seeded.user_id, amount=1000, cash_account_id=cash_account_id, transaction_date=date(2026, 1, 1)
    )
    await session.execute(
      text("""
        INSERT INTO transaction_voucher_links (company_id, user_id, transaction_id, journal_entry_id, allocated_amount, role)
        VALUES (:c, :u, :t, :e, 1000, 'bank_line')
      """),
      {"c": seeded.company_id, "u": seeded.user_id, "t": transaction_id, "e": entry_id},
    )
    await _refuses(session, seeded, entry_id, "(?i)linked bank transactions")

  async def test_refuses_retagging_in_a_locked_fiscal_period(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": seeded.fiscal_period_id})
    await _refuses(session, seeded, entry_id, "(?i)locked fiscal period")


class TestSourceTypeRetagCarveOut:
  async def test_blocks_a_bare_source_type_update_when_the_bypass_flag_is_not_set(self, session: AsyncSession) -> None:
    entry_id = await _posted(session, await seed_company(session))
    async with refused(session, IMMUTABLE):
      await session.execute(text("UPDATE journal_entries SET source_type = 'opening_balance' WHERE id = :id"), {"id": entry_id})

  async def test_allows_a_source_type_only_retag_when_the_bypass_flag_is_set(self, session: AsyncSession) -> None:
    entry_id = await _posted(session, await seed_company(session))
    async with sanctioned(session, "gnubok.allow_source_type_retag"):
      await session.execute(text("UPDATE journal_entries SET source_type = 'opening_balance' WHERE id = :id"), {"id": entry_id})
    assert await scalar(session, "SELECT source_type FROM journal_entries WHERE id = :id", id=entry_id) == "opening_balance"

  async def test_blocks_even_with_the_flag_when_another_field_also_changes(self, session: AsyncSession) -> None:
    entry_id = await _posted(session, await seed_company(session))
    async with refused(session, IMMUTABLE):
      async with sanctioned(session, "gnubok.allow_source_type_retag"):
        await session.execute(text("UPDATE journal_entries SET source_type = 'opening_balance', description = 'tampered' WHERE id = :id"), {"id": entry_id})

  async def test_blocks_even_with_the_flag_when_the_target_source_type_is_not_opening_balance(self, session: AsyncSession) -> None:
    entry_id = await _posted(session, await seed_company(session))
    async with refused(session, IMMUTABLE):
      async with sanctioned(session, "gnubok.allow_source_type_retag"):
        await session.execute(text("UPDATE journal_entries SET source_type = 'system' WHERE id = :id"), {"id": entry_id})


class TestTransactionLinkNotOpeningBalance:
  async def test_refuses_inserting_a_transaction_linked_to_an_opening_balance_entry(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded, source_type="opening_balance")
    async with refused(session, OPENING_BALANCE_LINK):
      await insert_transaction(session, seeded.company_id, seeded.user_id, amount=5000, journal_entry_id=entry_id)

  async def test_refuses_updating_journal_entry_id_to_point_at_an_opening_balance_entry(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded, source_type="opening_balance")
    transaction_id = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=5000)
    async with refused(session, OPENING_BALANCE_LINK):
      await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": entry_id, "id": transaction_id})

  async def test_allows_linking_to_an_ordinary_entry_and_unlinking_back_to_null(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded)
    transaction_id = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=5000)
    linked = "SELECT journal_entry_id FROM transactions WHERE id = :id"
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": entry_id, "id": transaction_id})
    assert await scalar(session, linked, id=transaction_id) == entry_id
    await session.execute(text("UPDATE transactions SET journal_entry_id = NULL WHERE id = :id"), {"id": transaction_id})
    assert await scalar(session, linked, id=transaction_id) is None

  async def test_leaves_updates_that_do_not_change_journal_entry_id_alone(self, session: AsyncSession) -> None:
    """A same-value SET must not raise although the trigger's UPDATE OF column list matches."""
    seeded = await seed_company(session)
    entry_id = await _posted(session, seeded)
    transaction_id = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=5000, journal_entry_id=entry_id)
    await session.execute(text("UPDATE transactions SET journal_entry_id = journal_entry_id, description = 'touched' WHERE id = :id"), {"id": transaction_id})
    assert await scalar(session, "SELECT description FROM transactions WHERE id = :id", id=transaction_id) == "touched"
