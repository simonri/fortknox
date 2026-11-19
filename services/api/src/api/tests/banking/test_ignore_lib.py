"""Port of src/lib/transactions/__tests__/ignore.test.ts (12): set_transaction_ignored (api.transactions.ignore,
ported early by banking.api.02; issue #1661), the shared core behind the ignore route, the v1 verb and the MCP
executor.

The TS queued each Supabase answer; here the transaction and its anchors (voucher links, invoice and supplier
payments) are database rows. A failing fetch is the read itself failing (a renamed column), a failing update a
BEFORE trigger raising the queued SQLSTATE; both surface as the raised error with that SQLSTATE.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.conftest import fetch_row, insert_transaction, refuse, replica
from api.tests.banking.match_fakes import insert_invoice
from api.transactions.ignore import IgnoreDone, IgnoreRefused, set_transaction_ignored
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, **columns)


async def updates_seen(session: AsyncSession) -> Any:
  """Records every UPDATE of transactions (the TS's findCalls('transactions', 'update'))."""
  await session.execute(text("CREATE TEMP TABLE IF NOT EXISTS seen_updates (is_ignored boolean)"))
  await session.execute(
    text("""
      CREATE OR REPLACE FUNCTION pg_temp.record_update() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN INSERT INTO seen_updates VALUES (NEW.is_ignored); RETURN NEW; END $$
    """)
  )
  await session.execute(text("CREATE TRIGGER record_update BEFORE UPDATE ON transactions FOR EACH ROW EXECUTE FUNCTION pg_temp.record_update()"))


async def seen(session: AsyncSession) -> list[bool]:
  return [r[0] for r in (await session.execute(text("SELECT is_ignored FROM seen_updates"))).all()]


async def je(session: AsyncSession, company: UUID, user: User) -> UUID:
  from api.tests.ledger.conftest import insert_entry, insert_period

  period = await insert_period(session, company, user.id)
  entry, _ = await insert_entry(session, company, user.id, period, [("1930", 0, 100), ("6110", 100, 0)])
  return entry


class TestRefusals:
  async def test_returns_404_tx_categorize_tx_not_found_when_the_row_is_not_in_this_company(self, session: AsyncSession, company: UUID) -> None:
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(uuid4()), True)
    assert outcome == IgnoreRefused(code="TX_CATEGORIZE_TX_NOT_FOUND", status=404)
    assert await seen(session) == []

  async def test_refuses_a_directly_booked_row_without_consulting_the_junction_tables(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, journal_entry_id=await je(session, company, user))
    await updates_seen(session)
    # The junction tables are not read: a missing one would fail the lookup.
    await session.execute(text("ALTER TABLE transaction_voucher_links RENAME TO tvl_hidden"))
    outcome = await set_transaction_ignored(session, company, str(t), True)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    assert await seen(session) == []

  async def test_refuses_a_bulk_booked_row_anchored_only_through_transaction_voucher_links(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    async with replica(session):
      await session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, :t, :je, -100, 'bank_line')
        """),
        {"u": user.id, "c": company, "t": t, "je": uuid4()},
      )
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(t), True)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    assert await seen(session) == []

  async def test_refuses_a_multi_allocated_row_anchored_only_through_invoice_payments(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    inv = await insert_invoice(session, company, user.id)
    async with replica(session):
      await session.execute(
        text("""
          INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, transaction_id)
          VALUES (:u, :c, :inv, '2026-03-01', 100, 'SEK', :t)
        """),
        {"u": user.id, "c": company, "inv": inv, "t": t},
      )
    outcome = await set_transaction_ignored(session, company, str(t), True)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)

  async def test_refuses_a_row_anchored_only_through_supplier_invoice_payments(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    async with replica(session):
      await session.execute(
        text("""
          INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, transaction_id)
          VALUES (:u, :c, :si, '2026-03-01', 100, 'SEK', :t)
        """),
        {"u": user.id, "c": company, "si": uuid4(), "t": t},
      )
    outcome = await set_transaction_ignored(session, company, str(t), True)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)

  async def test_throws_with_the_sqlstate_when_the_fetch_itself_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    await session.execute(text("ALTER TABLE transactions RENAME COLUMN is_ignored TO is_ignored_gone"))
    with pytest.raises(Exception) as raised:
      await set_transaction_ignored(session, company, str(t), True)
    assert raised.value.code == "42703"  # type: ignore[attr-defined]
    assert "is_ignored" in str(raised.value)


class TestWrites:
  async def test_flips_is_ignored_on_an_unbooked_row_scoped_to_the_company_happy_path(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(t), True)
    assert outcome == IgnoreDone(transaction_id=str(t), is_ignored=True, changed=True, dry_run=False)
    assert await seen(session) == [True]
    assert (await fetch_row(session, "transactions", t))["is_ignored"] is True
    # Defense in depth: the update is filtered by company_id, not just id: another company's id changes nothing.
    other = await set_transaction_ignored(session, uuid4(), str(t), False)
    assert other == IgnoreRefused(code="TX_CATEGORIZE_TX_NOT_FOUND", status=404)

  async def test_is_idempotent_an_already_ignored_row_returns_changed_false_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, is_ignored=True)
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(t), True)
    assert isinstance(outcome, IgnoreDone)
    assert (outcome.ok, outcome.is_ignored, outcome.changed) == (True, True, False)
    assert await seen(session) == []

  async def test_dry_run_reports_what_would_change_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(t), True, dry_run=True)
    assert isinstance(outcome, IgnoreDone)
    assert (outcome.ok, outcome.changed, outcome.dry_run) == (True, True, True)
    assert await seen(session) == []

  async def test_restore_clears_the_flag_without_the_booked_check(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, is_ignored=True)
    await updates_seen(session)
    await session.execute(text("ALTER TABLE transaction_voucher_links RENAME TO tvl_hidden"))
    outcome = await set_transaction_ignored(session, company, str(t), False)
    assert isinstance(outcome, IgnoreDone)
    assert (outcome.ok, outcome.is_ignored, outcome.changed) == (True, False, True)
    assert await seen(session) == [False]

  async def test_restore_on_a_row_that_is_not_ignored_is_a_no_op(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, tx_date=date(2026, 3, 2))
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(t), False)
    assert isinstance(outcome, IgnoreDone)
    assert (outcome.ok, outcome.is_ignored, outcome.changed) == (True, False, False)
    assert await seen(session) == []

  async def test_throws_when_the_update_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    async with refuse(session, "transactions", "UPDATE", message="db down", errcode="57P01"):
      with pytest.raises(Exception) as raised:
        await set_transaction_ignored(session, company, str(t), True)
    assert raised.value.code == "57P01"  # type: ignore[attr-defined]
