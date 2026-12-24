"""Port of tests/pg/bank-anchor-audit.pg.test.ts (4): migration 20261121150000 (#2407). A bank row's booking that moves
to another verifikat or is released leaves an audit_log row, on the pointer (transactions.journal_entry_id) and on the
junction (transaction_voucher_links, with role and allocated_amount), under the person who moved it. These run the
statements the correction, the storno (release_reversed_entry_transactions plus the engine's junction cleanup) and
delete_last_voucher issue. A first booking and every other update of the row write nothing.

The behandlingshistorik case waits for reports.api.03's port of the RPC (needs_stub)."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.reports.behandlingshistorik import behandlingshistorik_sources
from api.tests.banking.pg_world import insert_cash_account, insert_transaction, rows, subset
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, seed_company
from api.transactions.service import release_reversed_entry_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DAY = date(2026, 3, 10)
BANK_LINES = (Line("1930", debit_amount=700), Line("3001", credit_amount=700))
ANCHOR_COLUMNS = {"amount", "cash_account_id", "company_id", "currency", "date", "description", "id", "journal_entry_id", "user_id"}


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  cash: str

  async def sql(self, statement: str, **params: Any) -> None:
    await self.session.execute(text(statement), params)

  async def audit_rows(self, table: str, record_id: UUID) -> list[dict[str, Any]]:
    return await rows(
      self.session,
      """SELECT action, company_id, user_id, actor_type, old_state, new_state FROM audit_log
          WHERE table_name = :t AND record_id = :r ORDER BY created_at, id""",
      t=table,
      r=record_id,
    )

  async def bank_entry(self) -> UUID:
    return await insert_posted_journal_entry(self.session, self.owner, voucher_number=1, entry_date=DAY, description="Verifikat", lines=BANK_LINES)

  async def booked_row(self, entry: UUID) -> tuple[UUID, UUID]:
    """A bank row booked on `entry` through both anchors, written as INSERTs (a first booking)."""
    tx = await insert_transaction(
      self.session,
      self.owner.company_id,
      self.owner.user_id,
      transaction_date=DAY,
      amount=700,
      cash_account_id=self.cash,
      journal_entry_id=entry,
    )
    link = uuid4()
    await self.sql(
      """INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
         VALUES (:id, :u, :c, :t, :je, 700, 'bank_line')""",
      id=link,
      u=self.owner.user_id,
      c=self.owner.company_id,
      t=tx,
      je=entry,
    )
    return UUID(tx), link

  async def reverse(self, entry: UUID) -> None:
    await self.sql("UPDATE journal_entries SET status = 'reversed' WHERE id = :id", id=entry)

  async def correction_of(self, original: UUID) -> UUID:
    """A posted correction of `original`, which is reversed first."""
    await self.reverse(original)
    return await insert_posted_journal_entry(
      self.session, self.owner, voucher_number=2, entry_date=DAY, description="Rättelse", lines=BANK_LINES, correction_of_id=original
    )


@pytest_asyncio.fixture
async def w(session: AsyncSession) -> World:
  owner = await seed_company(session)
  return World(session, owner, await insert_cash_account(session, owner.company_id, "1930", is_primary=True))


class TestBankAnchorAudit:
  async def test_a_first_booking_and_other_updates_of_the_bank_row_write_nothing(self, w: World) -> None:
    tx, link = await w.booked_row(await w.bank_entry())
    async with as_user(w.session, w.owner.user_id):
      await w.sql("UPDATE transactions SET is_business = true, description = 'Ny titel' WHERE id = :id", id=tx)
      await w.sql("UPDATE transaction_voucher_links SET updated_at = now() WHERE id = :id", id=link)
    assert await w.audit_rows("transactions", tx) == []
    assert await w.audit_rows("transaction_voucher_links", link) == []

  async def test_a_correction_moving_both_anchors_is_logged_once_each_under_the_person_with_role_and_amount(self, w: World) -> None:
    owner = w.owner
    original = await w.bank_entry()
    tx, link = await w.booked_row(original)
    # A counterparty that is an individual: its org number is a personnummer.
    await w.sql("UPDATE transactions SET counterparty_org_number = '198001011234', counterparty_iban = 'SE4550000000058398257466' WHERE id = :id", id=tx)
    correction = await w.correction_of(original)

    async with as_user(w.session, owner.user_id):
      # The correction's two relink statements.
      for table in ("transactions", "transaction_voucher_links"):
        await w.sql(
          f"UPDATE {table} SET journal_entry_id = :to WHERE company_id = :c AND journal_entry_id = :from_", c=owner.company_id, from_=original, to=correction
        )

    [pointer] = await w.audit_rows("transactions", tx)
    by_the_person = {"action": "UPDATE", "company_id": owner.company_id, "user_id": owner.user_id}
    assert subset(pointer, {**by_the_person, "actor_type": "user"})
    assert (pointer["old_state"]["journal_entry_id"], pointer["new_state"]["journal_entry_id"]) == (str(original), str(correction))
    # Only the columns that name the row and its booking: the counterparty's org number (a personnummer for an
    # individual) and IBAN never enter the log.
    assert set(pointer["old_state"]) == ANCHOR_COLUMNS
    assert set(pointer["new_state"]) == ANCHOR_COLUMNS
    assert not re.search("198001011234|SE4550000000058398257466", json.dumps(pointer, default=str))

    [junction] = await w.audit_rows("transaction_voucher_links", link)
    assert subset(junction, by_the_person)
    assert subset(junction["old_state"], {"transaction_id": str(tx), "journal_entry_id": str(original), "role": "bank_line"})
    assert subset(junction["new_state"], {"journal_entry_id": str(correction), "role": "bank_line"})
    assert junction["old_state"]["allocated_amount"] == 700

  async def test_a_storno_release_and_the_junction_cleanup_are_logged_the_dropped_link_with_its_role_and_amount(self, w: World) -> None:
    owner = w.owner
    entry = await w.bank_entry()
    tx, link = await w.booked_row(entry)
    await w.reverse(entry)

    async with as_user(w.session, owner.user_id):
      assert (await release_reversed_entry_transactions(w.session, owner.company_id, entry))["released"] == 1
      # The engine's junction cleanup for the reversed verifikat.
      await w.sql("DELETE FROM transaction_voucher_links WHERE company_id = :c AND journal_entry_id = :je", c=owner.company_id, je=entry)

    [pointer] = await w.audit_rows("transactions", tx)
    assert (pointer["old_state"]["journal_entry_id"], pointer["new_state"]["journal_entry_id"]) == (str(entry), None)

    [junction] = await w.audit_rows("transaction_voucher_links", link)
    assert subset(junction, {"action": "DELETE", "company_id": owner.company_id, "user_id": owner.user_id, "new_state": None})
    assert subset(junction["old_state"], {"transaction_id": str(tx), "journal_entry_id": str(entry), "role": "bank_line"})
    assert junction["old_state"]["allocated_amount"] == 700

  @pytest.mark.needs_stub("api.reports.behandlingshistorik.behandlingshistorik_sources")
  async def test_behandlingshistorik_sources_returns_the_rows(self, w: World) -> None:
    original = await w.bank_entry()
    tx, link = await w.booked_row(original)
    correction = await w.correction_of(original)
    now, hour = datetime.now(UTC), timedelta(hours=1)
    async with as_user(w.session, w.owner.user_id):
      await w.sql("UPDATE transactions SET journal_entry_id = :je WHERE id = :id", id=tx, je=correction)
      await w.sql("UPDATE transaction_voucher_links SET journal_entry_id = :je WHERE id = :id", id=link, je=correction)
      sources = await behandlingshistorik_sources(w.session, w.owner.company_id, w.owner.fiscal_period_id, now - hour, now + hour, False)
    logged = {(a["table_name"], str(a["record_id"])) for a in sources["audit"]}
    assert {("transactions", str(tx)), ("transaction_voucher_links", str(link))} <= logged
