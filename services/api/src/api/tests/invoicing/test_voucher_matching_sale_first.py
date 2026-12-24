"""src/lib/invoices/__tests__/voucher-matching-sale-first.test.ts (6, invoicing.delta.13): link_invoice_to_voucher and the
sale-first rule (api.invoices.sale_first). A deferring company's invoice sent without its verifikat gets its sale booked by
the Bokför step before link_invoice_to_voucher records the existing voucher as its payment. The link is validated first, so
neither a link refusal nor a Bokför refusal writes anything.

The TS stubbed the rule and queued the reads; here the Bokför step (spied) and the RPC run for real."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.invoices import sale_first, voucher_matching
from api.invoices.book_service import Outcome, book_invoice
from api.invoices.voucher_matching import LinkOutcome, link_invoice_to_voucher
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice, insert_items, invoice_row, upsert_settings
from api.tests.invoicing.deferred_invoices import deferring_company, entry_count
from api.tests.ledger.conftest import insert_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ITEM = {"description": "Konsult", "quantity": 1, "unit": "st", "unit_price": 800, "line_total": 800, "vat_rate": 25, "vat_amount": 200}


class AccountsNotInChart(Exception):
  code = "ACCOUNTS_NOT_IN_CHART"


@dataclass
class World:
  session: AsyncSession
  company: UUID
  user: User
  # The steps the link ran, in order: "plan" and "book" (Bokför's dry run and its booking), "validate" and "rpc".
  steps: list[str] = field(default_factory=list)
  # What Bokför answers in place of the real step.
  answer: Callable[..., Awaitable[Outcome]] | None = None

  async def invoice(self, **columns: Any) -> UUID:
    """UNBOOKED_INVOICE: 800 kr + 25 % moms, sent without a verifikat."""
    values = {
      "invoice_number": "F-7",
      "invoice_date": date(2026, 5, 2),
      "due_date": date(2026, 6, 1),
      "subtotal": 800,
      "vat_amount": 200,
      "total": 1000,
      "paid_amount": 0,
      "remaining_amount": 1000,
      **columns,
    }
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, status="sent", **values)
    await insert_items(self.session, invoice_id, [ITEM])
    return invoice_id

  async def payment(self, credit: int = 1000) -> UUID:
    period = await self.session.scalar(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": self.company})
    lines = [("1930", credit, 0), ("1510", 0, credit)]
    entry, _ = await insert_entry(
      self.session, self.company, self.user.id, period, lines, entry_date=date(2026, 5, 20), description="Inbetalning", voucher_number=900
    )
    return entry

  async def link(self, invoice_id: UUID, entry: UUID) -> LinkOutcome:
    return await link_invoice_to_voucher(self.session, self.user.id, self.company, invoice_id=str(invoice_id), journal_entry_id=str(entry))

  async def assert_nothing_written(self, invoice_id: UUID, entries: int) -> None:
    assert await entry_count(self.session, self.company) == entries
    stored = await invoice_row(self.session, invoice_id)
    assert (stored["status"], stored["paid_amount"], stored["journal_entry_id"]) == ("sent", 0, None)


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  await deferring_company(session, monkeypatch, company, user)
  world = World(session, company, user)
  validate, commit = voucher_matching.validate_voucher_for_invoice_link, posting_port.commit_sql_posting

  async def bokfor(s: AsyncSession, **kwargs: Any) -> Outcome:
    world.steps.append("plan" if kwargs["dry_run"] else "book")
    return await (world.answer or book_invoice)(s, **kwargs)

  async def validating(*args: Any) -> Any:
    world.steps.append("validate")
    return await validate(*args)

  async def committing(*args: Any, **kwargs: Any) -> Any:
    world.steps.append("rpc")
    return await commit(*args, **kwargs)

  monkeypatch.setattr(sale_first, "book_invoice", bokfor)
  monkeypatch.setattr(voucher_matching, "validate_voucher_for_invoice_link", validating)
  monkeypatch.setattr(posting_port, "commit_sql_posting", committing)
  return world


class TestSaleFirstForADeferringCompany:
  @pytest.mark.parametrize(("credit", "status"), [(1000, "paid"), (400, "partially_paid")])
  async def test_validates_the_link_books_the_sale_then_records_the_voucher_as_the_payment(self, w: World, credit: int, status: str) -> None:
    # A full payment, and a partial one too.
    invoice, entry = await w.invoice(), await w.payment(credit)
    outcome = await w.link(invoice, entry)
    assert outcome.ok and outcome.result is not None, outcome
    assert w.steps == ["plan", "validate", "book", "rpc"]
    stored = await invoice_row(w.session, invoice)
    assert (stored["status"], outcome.result["invoiceStatus"]) == (status, status)
    assert outcome.result["saleJournalEntryId"] == str(stored["journal_entry_id"])
    # The sale verifikat stands on the invoice date beside the linked one, which is the payment.
    sale = await w.session.execute(text("SELECT entry_date, status, source_type FROM journal_entries WHERE id = :e"), {"e": stored["journal_entry_id"]})
    assert tuple(sale.one()) == (date(2026, 5, 2), "posted", "invoice_created")
    assert (outcome.result["journalEntryId"], await entry_count(w.session, w.company)) == (str(entry), 2)

  async def test_a_link_the_validation_refuses_books_no_sale_and_never_calls_the_rpc(self, w: World) -> None:
    invoice = await w.invoice()
    outcome = await w.link(invoice, uuid4())
    assert (outcome.ok, outcome.code, outcome.details) == (False, "LINK_VOUCHER_VOUCHER_NOT_FOUND", None)
    assert w.steps == ["plan", "validate"]
    await w.assert_nothing_written(invoice, entries=0)

  async def test_a_bokfor_refusal_at_planning_answers_its_code_with_sale_first_and_writes_nothing(self, w: World) -> None:
    entry = await w.payment()
    await upsert_settings(w.session, w.company, w.user.id, bookkeeping_locked_through=date(2026, 1, 31))
    invoice = await w.invoice(invoice_date=date(2026, 1, 15))
    outcome = await w.link(invoice, entry)
    assert (outcome.ok, outcome.code) == (False, "PERIOD_LOCKED")
    assert outcome.details is not None and (outcome.details["sale_first"], outcome.details["invoice_id"]) == (True, str(invoice))
    assert w.steps == ["plan"]
    await w.assert_nothing_written(invoice, entries=1)

  async def test_a_bokfor_refusal_at_booking_answers_a_typed_error_by_its_own_code_and_never_calls_the_rpc(self, w: World) -> None:
    async def refuses_to_book(session: AsyncSession, **kwargs: Any) -> Outcome:
      if kwargs["dry_run"]:
        return await book_invoice(session, **kwargs)
      return Outcome(ok=False, code="INVOICE_BOOK_FAILED", error=AccountsNotInChart("Konto saknas"))

    w.answer = refuses_to_book
    invoice, entry = await w.invoice(), await w.payment()
    outcome = await w.link(invoice, entry)
    assert (outcome.ok, outcome.code) == (False, "ACCOUNTS_NOT_IN_CHART")
    assert outcome.details is not None and outcome.details["sale_first"] is True
    assert w.steps == ["plan", "validate", "book"]
    await w.assert_nothing_written(invoice, entries=1)

  @pytest.mark.parametrize("deferring", [True, False])
  async def test_an_invoice_that_needs_nothing_first_links_as_before(self, w: World, deferring: bool) -> None:
    # Booked at issue by a company that books there, or already booked by a deferring one.
    await upsert_settings(w.session, w.company, w.user.id, defer_invoice_booking=deferring)
    invoice, entry = await w.invoice(), await w.payment()
    issued = await book_invoice(w.session, company_id=w.company, user_id=w.user.id, log=voucher_matching.log, invoice_id=str(invoice))
    assert issued.ok, issued
    outcome = await w.link(invoice, entry)
    assert outcome.ok and outcome.result is not None, outcome
    assert outcome.result["saleJournalEntryId"] is None
    # No extra read: the RPC is the first step.
    assert w.steps == ["rpc"]
