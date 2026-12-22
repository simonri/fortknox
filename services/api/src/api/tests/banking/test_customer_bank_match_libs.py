"""What POST /transactions/{id}/match-invoice asks through book_customer_bank_match, ported ahead of its owners by
banking.delta.02: decideBankRowRebooking and bankRowRefusalCode (is-booked.test.ts), invoiceDocumentRefusal
(invoice-document-refusal.test.ts), paidLinesOreLeft (apply-invoice-payment.test.ts), the unattended ceiling and filed VAT
refusals of a match, and the befarad kundförlust hook. The owners port the rest of those files' cases.

The bank row's anchors are database rows (World, test_is_booked_lib).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.port_stub import PortStub
from api.invoices import book_customer_bank_match as match_module
from api.invoices import customer_loss_doubtful
from api.invoices.apply_invoice_payment import paid_lines_ore_left
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row, replica
from api.tests.banking.ingest_world import failing_statement
from api.tests.banking.match_fakes import Recorder, insert_invoice, recorder
from api.tests.banking.test_is_booked_lib import World
from api.tests.banking.test_transaction_match_invoice_route import MI, accrual, mi, tx
from api.transactions.invoice_document_refusal import invoice_document_refusal
from api.transactions.is_booked import bank_row_refusal_code, decide_bank_row_rebooking
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["mi", "recorder"]


@pytest.fixture
def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


async def booked_from(world: World, status: str = "posted") -> str:
  """A verifikat booked from the bank row, as the categorize and book doors write it."""
  entry = await world.entry(status)
  async with replica(world.session):
    await world.session.execute(
      text("UPDATE journal_entries SET source_type = 'bank_transaction', source_id = CAST(:t AS uuid) WHERE id = CAST(:e AS uuid)"),
      {"t": world.tx_id, "e": entry},
    )
  return entry


async def corrected(world: World, original: str) -> str:
  """A posted correction of a reversed verifikat."""
  correction = await world.entry()
  async with replica(world.session):
    await world.session.execute(
      text("UPDATE journal_entries SET source_type = 'correction', correction_of_id = CAST(:o AS uuid) WHERE id = CAST(:e AS uuid)"),
      {"o": original, "e": correction},
    )
  return correction


def refused(via: str, entry: str | None, undo: str | None, voucher: str | None, replaceable: bool = False) -> dict[str, Any]:
  return {"outcome": "refuse", "via": via, "journalEntryId": entry, "voucher": voucher, "replaceable": replaceable, "undo": undo}


@pytest.mark.asyncio
class TestDecideBankRowRebooking:
  async def test_lets_an_unbooked_row_through(self, session: AsyncSession, company: UUID, world: World) -> None:
    assert await decide_bank_row_rebooking(session, company, world.tx, replace=False) == {"outcome": "open"}

  async def test_refuses_the_rows_own_categorization_unless_asked_then_replaces_it(self, session: AsyncSession, company: UUID, world: World) -> None:
    own = await booked_from(world)
    row = {"id": world.tx_id, "journal_entry_id": own}
    assert await decide_bank_row_rebooking(session, company, row, replace=False) == refused("pointer", own, "uncategorize", "A1", True)
    assert await decide_bank_row_rebooking(session, company, row, replace=True) == {"outcome": "replace", "journalEntryId": own}

  async def test_never_replaces_a_reconciliation_link(self, session: AsyncSession, company: UUID, world: World) -> None:
    own = await booked_from(world)
    row = {"id": world.tx_id, "journal_entry_id": own, "reconciliation_method": "manual"}
    assert await decide_bank_row_rebooking(session, company, row, replace=True) == refused("reconciliation", own, "unlink", "A1")

  async def test_never_replaces_a_link_only_row_or_a_pointer_booked_from_another_source(self, session: AsyncSession, company: UUID, world: World) -> None:
    other = await world.entry()
    assert await decide_bank_row_rebooking(session, company, {"id": world.tx_id, "journal_entry_id": other}, replace=True) == refused(
      "pointer", other, "uncategorize", "A1"
    )
    await world.link(other)
    assert await decide_bank_row_rebooking(session, company, world.tx, replace=True) == refused("link", other, "reverse_voucher", "A1")

  async def test_never_replaces_the_rows_own_verifikat_while_a_link_or_the_verifikat_itself_names_another(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    own, other = await booked_from(world), await booked_from(world)
    row = {"id": world.tx_id, "journal_entry_id": own}
    assert await decide_bank_row_rebooking(session, company, row, replace=True) == refused("named", other, "reverse_voucher", "A2")
    await world.link(other)
    assert await decide_bank_row_rebooking(session, company, row, replace=True) == refused("pointer", own, "uncategorize", "A1")

  async def test_refuses_an_ignored_row_before_it_reads_anything(self, session: AsyncSession, company: UUID, world: World) -> None:
    assert await decide_bank_row_rebooking(session, company, {**world.tx, "is_ignored": True}, replace=True) == refused("ignored", None, "restore", None)

  async def test_a_reversed_pointer_opens_the_row_until_a_correction_of_it_stands(self, session: AsyncSession, company: UUID, world: World) -> None:
    old = await booked_from(world, "reversed")
    row = {"id": world.tx_id, "journal_entry_id": old}
    assert await decide_bank_row_rebooking(session, company, row, replace=False) == {"outcome": "open"}
    correction = await corrected(world, old)
    assert await decide_bank_row_rebooking(session, company, row, replace=True) == refused("link", correction, "reverse_voucher", "A2")

  async def test_refuses_a_row_only_a_verifikat_names_or_the_correction_of_one(self, session: AsyncSession, company: UUID, world: World) -> None:
    old = await booked_from(world, "reversed")
    correction = await corrected(world, old)
    assert await decide_bank_row_rebooking(session, company, world.tx, replace=False) == refused("named", correction, "reverse_voucher", "A2")
    named = await booked_from(world)
    assert await decide_bank_row_rebooking(session, company, world.tx, replace=False) == refused("named", named, "reverse_voucher", "A3")

  @pytest.mark.parametrize("table", ["transaction_voucher_links", "journal_entries"])
  async def test_fails_closed_on_a_read_error(self, session: AsyncSession, company: UUID, world: World, table: str) -> None:
    async with failing_statement(session, f"FROM {table}"):
      verdict = await decide_bank_row_rebooking(session, company, world.tx, replace=True)
    assert verdict == refused("read_error", None, None, None)

  def test_answers_one_code_for_an_ignored_row_and_never_calls_a_failed_read_booked(self) -> None:
    codes = [bank_row_refusal_code({"via": via}, "DOOR_BOOKED") for via in ("ignored", "read_error", "pointer", "link", "named")]
    assert codes == ["BANK_ROW_IGNORED", "BANK_ROW_READ_FAILED", "DOOR_BOOKED", "DOOR_BOOKED", "DOOR_BOOKED"]


class TestInvoiceDocumentRefusal:
  @pytest.mark.parametrize(
    ("invoice", "refusal"),
    [
      ({}, None),
      ({"document_type": "invoice", "credit_notes": [{"status": "cancelled"}, {"status": "draft", "creation_complete": False}]}, None),
      ({"document_type": "quote"}, {"code": "MATCH_INVOICE_NOT_INVOICE_TYPE", "details": {"documentType": "quote"}}),
      ({"credited_invoice_id": "inv-0"}, {"code": "MATCH_INVOICE_CREDIT_NOTE"}),
      ({"credit_notes": [{"status": "draft"}]}, {"code": "MATCH_INVOICE_CREDIT_NOTE", "details": {"reason": "active_credit_note"}}),
    ],
  )
  def test_refuses_what_carries_no_receivable(self, invoice: dict[str, Any], refusal: Any) -> None:
    assert invoice_document_refusal(invoice) == refusal


def row(account: str, debit: float, credit: float) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


class TestPaidLinesOreLeft:
  UP = {"total": 999.75, "paid_amount": 0, "remaining_amount": 999.75}
  DOWN = {"total": 1000.4, "paid_amount": 0, "remaining_amount": 1000.4}

  def test_rows_at_the_reskontra_figure_leave_the_ore_the_issue_verifikat_put_on_1510(self) -> None:
    left = paid_lines_ore_left(self.UP, [row("1930", 1000, 0), row("1510", 0, 999.75), row("3740", 0, 0.25)], "SEK", 1000)
    assert left == {"carried": 1000, "cleared": Decimal("999.75"), "left": Decimal("0.25")}
    left = paid_lines_ore_left(self.DOWN, [row("1930", 1000, 0), row("3740", 0.4, 0), row("1510", 0, 1000.4)], "SEK", 1000)
    assert left == {"carried": 1000, "cleared": Decimal("1000.4"), "left": Decimal("-0.4")}

  def test_rows_that_clear_what_1510_carries_leave_nothing(self) -> None:
    assert paid_lines_ore_left(self.UP, [row("1930", 1000, 0), row("1510", 0, 1000)], "SEK", 1000) is None
    assert paid_lines_ore_left(self.UP, [row("1930", 999.75, 0), row("3740", 0.25, 0), row("1510", 0, 1000)], "SEK", 1000) is None

  def test_asks_nothing_when_1510_carries_the_remainder_is_unread_or_the_invoice_is_foreign(self) -> None:
    lines = [row("1930", 1000, 0), row("1510", 0, 500)]
    assert paid_lines_ore_left(self.UP, lines, "SEK", 999.75) is None
    assert paid_lines_ore_left(self.UP, lines, "SEK", None) is None
    assert paid_lines_ore_left(self.UP, lines, "EUR", 1000) is None

  def test_1513_is_never_what_the_lines_clear(self) -> None:
    left = paid_lines_ore_left(self.UP, [row("1510", 0, 999.75), row("1513", 0, 0.25)], "SEK", 1000)
    assert left is not None and left["cleared"] == Decimal("999.75")


@pytest.mark.asyncio
class TestTheMatchBehindTheOtherDoors:
  """bookCustomerBankMatch's refusals no dashboard request reaches: an API key's ceiling, and a match nobody confirmed."""

  async def book(self, session: AsyncSession, company: UUID, user: User, **args: Any) -> tuple[UUID, UUID, dict[str, Any]]:
    t = await tx(session, company, user, 12500)
    inv = await insert_invoice(session, company, user.id, status="sent", total=12500, invoice_date=date(2024, 6, 1))
    await accrual(session, company)
    ctx = OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))
    return t, inv, await match_module.book_customer_bank_match(ctx, {"transactionId": t, "invoiceId": inv, "overrideVia": "test", **args})

  UNATTENDED = {
    "match": {"method": "auto_ocr", "confidence": 0.99, "newState": {"rule": "ocr"}},
    "linkBasis": {"basis": "rule_ocr_reference", "evidence": {"rule_id": "ocr"}},
  }

  async def test_a_key_above_its_ceiling_writes_nothing(self, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder) -> None:
    actor = CommitActor("api_key", "Nyckel", Decimal(12499))
    _, inv, outcome = await run_with_actor(actor, lambda: self.book(session, company, user))
    assert (outcome["ok"], outcome["code"]) == (False, "UNATTENDED_COMMIT_LIMIT_EXCEEDED")
    assert mi.created == []
    assert (await fetch_row(session, "invoices", inv))["status"] == "sent"

  async def test_a_key_within_its_ceiling_books_and_the_link_is_client_asserted(
    self, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder
  ) -> None:
    actor = CommitActor("api_key", "Nyckel", Decimal(12500))
    t, _, outcome = await run_with_actor(actor, lambda: self.book(session, company, user))
    assert outcome["ok"] is True, outcome
    assert (await fetch_row(session, "transactions", t))["link_basis"] == "client_asserted"

  async def test_an_unattended_match_is_refused_over_a_filed_vat_period(
    self, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked = []

    async def filed(_session: Any, _company: Any, posting: Any, subject: str) -> Any:
      asked.append((posting["entry_date"], subject))
      return {"code": "VAT_PERIOD_FILED", "details": {"period": "2024-06"}}

    monkeypatch.setattr(match_module, "filed_period_voucher_warning", filed)
    *_, outcome = await self.book(session, company, user, unattended=self.UNATTENDED)
    assert outcome["code"] == "MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD"
    assert outcome["details"] == {"entry_date": "2024-06-15", "period": "2024-06"}
    assert asked == [("2024-06-15", "bank_row")]
    assert mi.created == []

  async def test_an_unattended_match_logs_its_own_method_and_basis_on_every_link(
    self, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def unfiled(*_args: Any) -> None:
      return None

    monkeypatch.setattr(match_module, "filed_period_voucher_warning", unfiled)
    t, inv, outcome = await self.book(session, company, user, unattended=self.UNATTENDED)
    assert outcome["ok"] is True, outcome
    [(_, _, action, opts)] = recorder.match_log
    assert (action, opts["matchMethod"], opts["matchConfidence"], opts["newState"]["rule"]) == ("auto_matched", "auto_ocr", 0.99, "ocr")
    bank_row = await fetch_row(session, "transactions", t)
    assert (bank_row["link_basis"], bank_row["link_evidence"]) == ("rule_ocr_reference", {"rule_id": "ocr"})
    payment = (await session.execute(text("SELECT source, link_basis, link_evidence FROM invoice_payments WHERE invoice_id = :i"), {"i": inv})).one()
    assert tuple(payment) == ("bank", "rule_ocr_reference", {"rule_id": "ocr"})


@pytest.mark.asyncio
class TestReleaseDoubtfulReserveAfterChange:
  async def test_only_an_invoice_with_a_kundforlust_decision_goes_on_to_the_release(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv = await insert_invoice(session, company, user.id)
    params = {"invoiceId": inv, "entryDate": "2026-05-01", "trigger": "payment"}
    await customer_loss_doubtful.release_doubtful_reserve_after_change(session, company, user.id, params)

    await session.execute(
      text("""
        INSERT INTO invoice_write_offs (id, company_id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, journal_entry_id, reason, decided_by)
        VALUES (gen_random_uuid(), :c, :i, 'doubtful', '2026-04-01', 100, 100, 0, :e, 'Befarad', :u)
      """),
      {"c": company, "i": inv, "e": await posted_entry(session, company, user), "u": user.id},
    )
    with pytest.raises(PortStub):
      await customer_loss_doubtful.release_doubtful_reserve_after_change(session, company, user.id, params)
