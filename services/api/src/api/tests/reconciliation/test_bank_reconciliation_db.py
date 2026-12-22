"""Database-backed cases for the early port of bank-reconciliation.ts (its own test file, bank-reconciliation.test.ts, is
reconciliation.api.02's and drove the code over queued Supabase doubles). These run the ported SQL on real rows:
the 4-pass run (dry run and apply), the status bridge, the manual link and its refusals, the 1:N split, and the
unlink. The other modules' stubbed helpers run their TS bodies (tests/reconciliation/fakes.py)."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.reconciliation import bank_reconciliation as bank
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction
from api.tests.reconciliation.fakes import MatchLog, install_fakes
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def match_log(monkeypatch: pytest.MonkeyPatch) -> MatchLog:
  return install_fakes(monkeypatch)


async def voucher(session: AsyncSession, s: Seeded, number: int, amount: int, on: date, account: str = "1930") -> UUID:
  """A posted verifikat moving `amount` on the bank account (+ in, - out)."""
  if amount >= 0:
    lines = (Line(account, debit_amount=amount), Line("3001", credit_amount=amount))
  else:
    lines = (Line(account, credit_amount=-amount), Line("5010", debit_amount=-amount))
  return await insert_posted_journal_entry(session, s, voucher_number=number, entry_date=on, lines=lines)


async def pointer(session: AsyncSession, tx: UUID) -> str | None:
  value = (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :t"), {"t": tx})).scalar()
  return None if value is None else str(value)


class TestRunReconciliation:
  async def test_dry_run_proposes_and_apply_links_with_a_match_event(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await voucher(session, tenant, 1, 1250, date(2026, 6, 15))
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=1250, transaction_date=date(2026, 6, 15))
    preview = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=True)
    assert [(m.transaction["id"], m.gl_line["journal_entry_id"], m.method, m.confidence) for m in preview.matches] == [(str(tx), str(je), "auto_exact", 0.95)]
    assert await pointer(session, tx) is None

    applied = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, confidence_threshold=0.9)
    assert (applied.applied, applied.errors, applied.candidates) == (1, 0, 1)
    assert await pointer(session, tx) == str(je)
    assert [c[2] for c in match_log.calls] == ["matched"]

  async def test_a_below_floor_match_is_persisted_as_a_suggestion(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await voucher(session, tenant, 1, -400, date(2026, 6, 12))
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-400, transaction_date=date(2026, 6, 14))
    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, confidence_threshold=0.9, persist_suggestions=True)
    assert (result.applied, result.skipped_below_threshold, result.suggested) == (0, 1, 1)
    row = (await session.execute(text("SELECT potential_journal_entry_id, potential_match_method FROM transactions WHERE id = :t"), {"t": tx})).one()
    assert (str(row[0]), row[1]) == (str(je), "auto_date_range")


class TestStatus:
  async def test_bridge_of_a_partly_linked_account(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await voucher(session, tenant, 1, 1000, date(2026, 6, 1))
    await voucher(session, tenant, 2, -300, date(2026, 6, 2))
    await insert_transaction(session, tenant.company_id, tenant.user_id, amount=1000, transaction_date=date(2026, 6, 1), journal_entry_id=je)
    await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-50, transaction_date=date(2026, 6, 3))
    status = await bank.get_reconciliation_status(session, tenant.company_id, "2026-01-01", "2026-12-31")
    assert status["bank_transaction_total"] == Decimal(950)
    assert status["gl_1930_period_movement"] == Decimal(700)
    assert status["difference"] == Decimal(250)
    assert (status["matched_count"], status["unmatched_transaction_count"], status["unmatched_gl_line_count"]) == (1, 1, 1)
    assert status["unmatched_gl_line_total"] == Decimal(-300)
    # 250 - (-50) + (-300) = 0: every krona of the difference sits in a list.
    assert status["unexplained_difference"] == 0
    assert status["is_reconciled"] is False


class TestManualLink:
  async def test_links_a_free_row_and_refuses_a_second_link(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await voucher(session, tenant, 1, -200, date(2026, 6, 1))
    other = await voucher(session, tenant, 2, -200, date(2026, 6, 1))
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-200)
    assert await bank.manual_link(session, tenant.company_id, str(tx), str(je), tenant.user_id, link_basis="user_confirmed") == {"success": True}
    assert await pointer(session, tx) == str(je)
    again = await bank.manual_link(session, tenant.company_id, str(tx), str(other), tenant.user_id, link_basis="user_confirmed")
    assert again["code"] == "TRANSACTION_ALREADY_LINKED"

  async def test_a_chosen_link_records_its_basis_and_carries_the_rows_underlag(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    """crm#1101: the document pinned on the row goes onto the verifikat; without anchor_underlag it stays off."""
    for number, chosen in ((1, True), (2, False)):
      je = await voucher(session, tenant, number, -200, date(2026, 6, 1))
      tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-200)
      doc = uuid4()
      await session.execute(
        text("""
          INSERT INTO document_attachments (id, company_id, user_id, uploaded_by, file_name, storage_path, mime_type, file_size_bytes, sha256_hash)
          VALUES (:id, :c, :u, :u, 'kvitto.pdf', :path, 'application/pdf', 4, :sha)
        """),
        {"id": doc, "c": tenant.company_id, "u": tenant.user_id, "path": f"documents/{tenant.company_id}/{doc}.pdf", "sha": doc.hex * 2},
      )
      await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": tx})
      options: dict[str, Any] = {"anchor_underlag": True, "link_basis": "user_confirmed"} if chosen else {"link_basis": "rule_amount_date"}
      assert await bank.manual_link(session, tenant.company_id, str(tx), str(je), tenant.user_id, **options) == {"success": True}
      basis = (await session.execute(text("SELECT link_basis FROM transactions WHERE id = :t"), {"t": tx})).scalar_one()
      anchored = (await session.execute(text("SELECT journal_entry_id FROM document_attachments WHERE id = :d"), {"d": doc})).scalar_one()
      assert (basis, anchored) == (options["link_basis"], je if chosen else None)

  async def test_refusal_codes(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await voucher(session, tenant, 1, -200, date(2026, 6, 1), account="1931")
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-200)
    missing = await bank.manual_link(session, tenant.company_id, str(uuid4()), str(je), tenant.user_id, link_basis="user_confirmed")
    assert missing == {"success": False, "error": "Transaktionen kunde inte hittas.", "code": "TRANSACTION_NOT_FOUND"}
    no_entry = await bank.manual_link(session, tenant.company_id, str(tx), str(uuid4()), tenant.user_id, link_basis="user_confirmed")
    assert no_entry["code"] == "ENTRY_NOT_FOUND"
    no_line = await bank.manual_link(session, tenant.company_id, str(tx), str(je), tenant.user_id, link_basis="user_confirmed")
    assert no_line == {"success": False, "error": "Verifikationen saknar rad på 1930", "code": "NOT_SETTLED"}


class TestSplitAndUnlink:
  async def test_splits_one_row_over_two_verifikat_and_unlinks_every_anchor(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    a = await voucher(session, tenant, 1, -500, date(2026, 6, 1))
    b = await voucher(session, tenant, 2, -300, date(2026, 6, 1))
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-800)
    short = await bank.link_transaction_to_vouchers(
      session, tenant.company_id, str(tx), [{"journal_entry_id": str(a), "amount": -400}, {"journal_entry_id": str(b)}], tenant.user_id
    )
    assert short == {"success": False, "error": "Fördelningen (-700) stämmer inte med transaktionens belopp (-800).", "code": "NOT_SETTLED"}

    result = await bank.link_transaction_to_vouchers(
      session, tenant.company_id, str(tx), [{"journal_entry_id": str(a)}, {"journal_entry_id": str(b)}], tenant.user_id
    )
    assert result["success"] is True
    assert result["allocations"] == [{"journal_entry_id": str(a), "amount": Decimal(-500)}, {"journal_entry_id": str(b), "amount": Decimal(-300)}]
    links = (await session.execute(text("SELECT count(*) FROM transaction_voucher_links WHERE transaction_id = :t AND role = 'bank_line'"), {"t": tx})).scalar()
    assert links == 2
    assert await bank.fetch_junction_linked_tx_ids(session, tenant.company_id, [str(tx)]) == {str(tx)}

    unlinked = await bank.unlink_reconciliation(session, tenant.company_id, str(tx), tenant.user_id)
    assert unlinked == {"success": True, "previousJournalEntryIds": [str(a), str(b)]}
    remaining = (await session.execute(text("SELECT count(*) FROM transaction_voucher_links WHERE transaction_id = :t"), {"t": tx})).scalar()
    assert remaining == 0
    assert [c[2] for c in match_log.calls] == ["matched", "unmatched"]
