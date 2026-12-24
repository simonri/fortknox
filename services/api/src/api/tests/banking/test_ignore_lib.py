"""Port of src/lib/transactions/__tests__/ignore.test.ts (21): set_transaction_ignored (api.transactions.ignore; issue
#1661), the shared core behind the ignore route, the v1 verb and the MCP executor.

The TS queued each Supabase answer; here the transaction, its verifikat and its anchors (a voucher link, an invoice or
supplier payment) are database rows, and is_booked is the database's own answer. A failing fetch is the read itself
failing (a renamed column), a failing update a BEFORE trigger raising the queued SQLSTATE; both surface as the raised
error with that SQLSTATE. The suggestion_log pair is replaced by a recorder, as the TS mocked it.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import fetch_row, insert_cash_account, insert_transaction, refuse, replica
from api.tests.banking.ingest_world import statements
from api.tests.banking.match_fakes import insert_invoice
from api.transactions import ignore as ignore_module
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


ON_BANK = (("1930", 0, 100), ("6110", 100, 0))
ANCHOR_TABLES = ("transaction_voucher_links", "invoice_payments", "supplier_invoice_payments")


async def je(session: AsyncSession, company: UUID, user: User, lines: Any = ON_BANK) -> UUID:
  from api.tests.ledger.conftest import insert_entry, insert_period

  period = await insert_period(session, company, user.id)
  entry, _ = await insert_entry(session, company, user.id, period, lines)
  return entry


async def match_log(session: AsyncSession, transaction_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT user_id, action, previous_state, new_state FROM payment_match_log WHERE transaction_id = :t"), {"t": transaction_id}
  )
  return [dict(r) for r in rows.mappings().all()]


class Decisions:
  """snapshotSuggestions and recordDecisions (lib/suggestion-log/record, covered with its own port)."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.snapshots: list[tuple[Any, list[str], bool]] = []
    self.recorded: list[tuple[Any, ...]] = []

    async def snapshot(_session: Any, company_id: Any, transaction_ids: list[str]) -> dict[str, Any]:
      flagged = (await session.execute(text("SELECT is_ignored FROM transactions WHERE id = CAST(:t AS uuid)"), {"t": transaction_ids[0]})).scalar_one()
      self.snapshots.append((company_id, list(transaction_ids), flagged))
      return {"companyId": company_id, "byTransaction": {}}

    async def record(_session: Any, snapshot: Any, decisions: Any, user_id: Any) -> None:
      self.recorded.append((snapshot, decisions, user_id))

    monkeypatch.setattr(ignore_module.suggestion_log, "snapshot_suggestions", snapshot)
    monkeypatch.setattr(ignore_module.suggestion_log, "record_decisions", record)


@pytest.fixture(autouse=True)
def decisions(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Decisions:
  return Decisions(session, monkeypatch)


class TestRefusals:
  async def test_returns_404_tx_categorize_tx_not_found_when_the_row_is_not_in_this_company(self, session: AsyncSession, company: UUID) -> None:
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(uuid4()), True)
    assert outcome == IgnoreRefused(code="TX_CATEGORIZE_TX_NOT_FOUND", status=404)
    assert await seen(session) == []

  async def test_refuses_a_directly_booked_row_without_consulting_the_junction_tables(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user, journal_entry_id=await je(session, company, user))
    await updates_seen(session)
    async with statements(session) as sent:
      outcome = await set_transaction_ignored(session, company, str(t), True)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    assert not any("transaction_voucher_links" in s for s in sent)
    assert await seen(session) == []

  @pytest.mark.parametrize("anchor", ANCHOR_TABLES)
  async def test_refuses_a_row_booked_with_no_pointer_reading_no_anchor_table(self, session: AsyncSession, company: UUID, user: User, anchor: str) -> None:
    t = await tx(session, company, user)
    params = {"u": user.id, "c": company, "t": t, "je": await je(session, company, user)}
    async with replica(session):
      if anchor == "transaction_voucher_links":
        await session.execute(
          text("""
            INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
            VALUES (:u, :c, :t, :je, -100, 'bank_line')
          """),
          params,
        )
      else:
        invoice = await insert_invoice(session, company, user.id) if anchor == "invoice_payments" else uuid4()
        column = "invoice_id" if anchor == "invoice_payments" else "supplier_invoice_id"
        await session.execute(
          text(f"""
            INSERT INTO {anchor} (user_id, company_id, {column}, payment_date, amount, currency, transaction_id, journal_entry_id)
            VALUES (:u, :c, :inv, '2026-03-01', 100, 'SEK', :t, :je)
          """),
          {**params, "inv": invoice},
        )
    await updates_seen(session)
    async with statements(session) as sent:
      outcome = await set_transaction_ignored(session, company, str(t), True, user_id=user.id)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    assert not any(table in s for s in sent for table in ANCHOR_TABLES)
    assert await seen(session) == []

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
    async with statements(session) as sent:
      outcome = await set_transaction_ignored(session, company, str(t), False)
    assert not any("transaction_voucher_links" in s for s in sent)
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


class TestSuggestionLog:
  async def test_records_an_ignore_as_a_dismissal_with_the_suggestions_taken_before_the_flag_flips(
    self, session: AsyncSession, company: UUID, user: User, decisions: Decisions
  ) -> None:
    t = await tx(session, company, user)
    await set_transaction_ignored(session, company, str(t), True, user_id=user.id)
    assert decisions.snapshots == [(company, [str(t)], False)]
    [(snapshot, recorded, who)] = decisions.recorded
    assert snapshot["companyId"] == company
    assert recorded == [{"transactionId": str(t), "final": None, "checks": [{"id": "already_booked", "result": "pass", "detail": None}]}]
    assert who == user.id

  async def test_records_nothing_for_a_restore_a_dry_run_or_a_row_already_ignored(
    self, session: AsyncSession, company: UUID, user: User, decisions: Decisions
  ) -> None:
    await set_transaction_ignored(session, company, str(await tx(session, company, user, is_ignored=True)), False, user_id=user.id)
    await set_transaction_ignored(session, company, str(await tx(session, company, user)), True, dry_run=True, user_id=user.id)
    await set_transaction_ignored(session, company, str(await tx(session, company, user, is_ignored=True)), True, user_id=user.id)
    assert decisions.recorded == []


RELEASED = {"is_ignored": True, "journal_entry_id": None, "reconciliation_method": None, "is_business": None}


async def released(session: AsyncSession, transaction_id: UUID) -> dict[str, Any]:
  row = await fetch_row(session, "transactions", transaction_id)
  return {k: row[k] for k in RELEASED}


class TestAPointerAtAVerifikatNoLongerPosted:
  """The row reads as unbooked, but an ignored row may hold no pointer (CHECK transactions_is_ignored_no_journal_entry),
  so it goes with the flag."""

  @pytest_asyncio.fixture
  async def stale(self, session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
    entry = await je(session, company, user)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :e"), {"e": entry})
    return await tx(session, company, user, journal_entry_id=entry, is_business=True), entry

  async def test_releases_the_pointer_with_the_flag_logged_as_unmatched_and_reads_no_verifikat(
    self, session: AsyncSession, company: UUID, user: User, stale: tuple[UUID, UUID]
  ) -> None:
    t, entry = stale
    async with statements(session) as sent:
      outcome = await set_transaction_ignored(session, company, str(t), True, user_id=user.id)
    assert outcome == IgnoreDone(transaction_id=str(t), is_ignored=True, changed=True, dry_run=False)
    assert await released(session, t) == RELEASED
    [logged] = await match_log(session, t)
    assert (logged["user_id"], logged["action"]) == (user.id, "unmatched")
    assert logged["previous_state"] == {"journal_entry_id": str(entry), "reconciliation_method": None, "reason": "verifikat_no_longer_posted"}
    assert not any("journal_entries" in s for s in sent)

  async def test_refuses_when_no_person_is_named_to_record_the_unlink_for(self, session: AsyncSession, company: UUID, stale: tuple[UUID, UUID]) -> None:
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(stale[0]), True)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    assert await seen(session) == []

  async def test_a_dry_run_reports_the_change_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User, stale: tuple[UUID, UUID]) -> None:
    t, _ = stale
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(t), True, user_id=user.id, dry_run=True)
    assert outcome == IgnoreDone(transaction_id=str(t), is_ignored=True, changed=True, dry_run=True)
    assert await seen(session) == []
    assert await match_log(session, t) == []


# A sale typed in as a transaction and booked on the clearing account before the bank-anchor guard: nothing on 1930.
SALE_LINES = (("1580", 4277, 0), ("3001", 0, "3421.60"), ("2611", 0, "855.40"))


class TestAHandMadeRowWhoseVerifikatBooksNoBankLine:
  """PH 214."""

  async def sale(self, session: AsyncSession, company: UUID, user: User, lines: Any = SALE_LINES, **columns: Any) -> tuple[UUID, UUID]:
    await insert_cash_account(session, company, ledger_account="1930")
    entry = await je(session, company, user, lines)
    return await tx(session, company, user, amount=4277, journal_entry_id=entry, **columns), entry

  async def test_drops_the_link_and_ignores_the_row_in_one_write_logged_as_unmatched_the_verifikat_is_untouched(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t, entry = await self.sale(session, company, user)
    before = await fetch_row(session, "journal_entries", entry)
    await updates_seen(session)
    async with statements(session) as sent:
      outcome = await set_transaction_ignored(session, company, str(t), True, user_id=user.id)
    assert outcome == IgnoreDone(transaction_id=str(t), is_ignored=True, changed=True, dry_run=False)
    assert await seen(session) == [True]
    assert await released(session, t) == RELEASED
    [logged] = await match_log(session, t)
    assert (logged["user_id"], logged["action"]) == (user.id, "unmatched")
    assert logged["previous_state"] == {"journal_entry_id": str(entry), "reconciliation_method": None, "reason": "verifikat_books_no_bank_line"}
    assert logged["new_state"] == {"is_ignored": True}
    assert await fetch_row(session, "journal_entries", entry) == before
    assert not any("UPDATE journal_entr" in s for s in sent)

  async def test_still_refuses_a_normal_booking_the_verifikat_debits_the_bank_account(self, session: AsyncSession, company: UUID, user: User) -> None:
    t, entry = await self.sale(session, company, user, (("1930", 4277, 0), ("3001", 0, 4277)))
    outcome = await set_transaction_ignored(session, company, str(t), True, user_id=user.id)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    assert (await fetch_row(session, "transactions", t))["journal_entry_id"] == entry

  async def test_still_refuses_a_bank_feed_row_of_the_same_shape_money_moved_there(self, session: AsyncSession, company: UUID, user: User) -> None:
    t, _ = await self.sale(session, company, user, bank_connection_id=uuid4())
    await updates_seen(session)
    async with statements(session) as sent:
      outcome = await set_transaction_ignored(session, company, str(t), True, user_id=user.id)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    assert not any("journal_entries" in s for s in sent)
    assert await seen(session) == []

  async def test_still_refuses_when_no_person_is_named_to_record_the_unlink_for(self, session: AsyncSession, company: UUID, user: User) -> None:
    t, _ = await self.sale(session, company, user)
    async with statements(session) as sent:
      outcome = await set_transaction_ignored(session, company, str(t), True)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    assert not any("journal_entries" in s for s in sent)

  async def test_a_dry_run_reports_the_change_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    t, _ = await self.sale(session, company, user)
    await updates_seen(session)
    outcome = await set_transaction_ignored(session, company, str(t), True, user_id=user.id, dry_run=True)
    assert outcome == IgnoreDone(transaction_id=str(t), is_ignored=True, changed=True, dry_run=True)
    assert await seen(session) == []
    assert await match_log(session, t) == []

  async def test_refuses_when_the_pointer_changed_under_it(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    t, _ = await self.sale(session, company, user)
    find = ignore_module.find_stale_bank_anchors

    async def find_then_storno(*args: Any) -> set[str]:
      found = await find(*args)
      await session.execute(text("UPDATE transactions SET journal_entry_id = NULL WHERE id = :t"), {"t": t})
      return found

    monkeypatch.setattr(ignore_module, "find_stale_bank_anchors", find_then_storno)
    outcome = await set_transaction_ignored(session, company, str(t), True, user_id=user.id)
    assert outcome == IgnoreRefused(code="TX_IGNORE_ALREADY_BOOKED", status=409)
    assert (await fetch_row(session, "transactions", t))["is_ignored"] is False
    assert await match_log(session, t) == []
