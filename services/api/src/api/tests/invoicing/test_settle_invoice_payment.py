"""Port of src/lib/invoices/__tests__/settle-invoice-payment.test.ts (43): settle_invoice_payment over real invoices,
invoice_payments and verifikat rows.

The TS mocked the voucher helpers (createInvoicePaymentJournalEntry, createInvoiceCashEntry, createInvoiceCashPartialEntry,
checkPriorCashRecognition, createJournalEntry, findFiscalPeriod), cancelOrphanedPaymentEntry,
clearSettledInvoiceSuggestions and recordInvoiceDuplicateGuardBypass, and queued the invoice_payments
insert and the CAS update. Here those collaborators are recording fakes (a voucher helper posts a real 1930/1510
verifikat, which invoice_payments' foreign key needs); the payment row and the CAS update run against the database. A
CAS that "matched nothing" is a concurrent settle the fake helper makes while booking, and a refused statement is
conftest's `refuse`. Where the TS asserted a captured insert or update, the case reads the row back, and where it asserted
the CAS filter, another payment moves paid_amount while the voucher is booked.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine, invoice_entries
from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.cancel_orphaned_entry import cancel_orphaned_payment_entry
from api.bookkeeping.propose_payment_lines import resolve_invoice_payment_source_type
from api.bookkeeping.rows import pg_row
from api.events.bus import event_bus
from api.invoices import invoice_payable
from api.invoices import settle_invoice_payment as settle_module
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.models.user import User
from api.settings import settings
from api.tests.invoicing.conftest import insert_invoice, refuse
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class World:
  session: AsyncSession
  company: UUID
  user: User
  period: UUID
  payment_calls: list[tuple[Any, ...]] = field(default_factory=list)
  cash_calls: list[tuple[Any, ...]] = field(default_factory=list)
  partial_calls: list[tuple[Any, ...]] = field(default_factory=list)
  prior_checks: list[tuple[Any, ...]] = field(default_factory=list)
  prior_result: dict[str, Any] = field(default_factory=lambda: {"ok": True})
  created: list[dict[str, Any]] = field(default_factory=list)
  bypasses: list[dict[str, Any]] = field(default_factory=list)
  cancelled: list[tuple[Any, ...]] = field(default_factory=list)
  cleared: list[tuple[Any, ...]] = field(default_factory=list)
  events: list[Any] = field(default_factory=list)
  posted_ids: list[str] = field(default_factory=list)
  # The payment helper's answer: "post" a verifikat, or None (no voucher produced).
  payment_result: str | None = "post"
  # A concurrent write made while the voucher is booked (the TS's CAS that matched nothing).
  during_booking: Callable[[], Awaitable[None]] | None = None

  async def voucher(self) -> str:
    entry, _ = await insert_entry(self.session, self.company, self.user.id, self.period, [("1930", 1, 0), ("1510", 0, 1)], entry_date=date(2026, 7, 12))
    return str(entry)

  async def registration(self, receivable: Any, **columns: Any) -> UUID:
    """The issue verifikat, with `receivable` on 1510."""
    lines = [("1510", Decimal(str(receivable)), 0), ("3001", 0, Decimal(str(receivable)))]
    entry, _ = await insert_entry(self.session, self.company, self.user.id, self.period, lines, entry_date=date(2026, 5, 1), source_type="invoice_created")
    return entry

  async def invoice(self, **columns: Any) -> dict[str, Any]:
    """payableInvoice: makeInvoice's row sent for 1 250 kr SEK, nothing paid, with Kund AB as its customer."""
    values: dict[str, Any] = {
      "invoice_number": "F-1001",
      "status": "sent",
      "currency": "SEK",
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "remaining_amount": 1250,
      "paid_amount": 0,
      **columns,
    }
    invoice_id = await insert_invoice(self.session, self.company, self.user.id, customer_id=None, **values)
    row = (await self.session.execute(text("SELECT * FROM invoices WHERE id = :id"), {"id": invoice_id})).mappings().one()
    return {**pg_row(row), "customer": {"name": "Kund AB"}}

  async def invoice_row(self, invoice: dict[str, Any]) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM invoices WHERE id = :id"), {"id": UUID(invoice["id"])})).mappings().one())

  async def payment_rows(self, invoice: dict[str, Any]) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM invoice_payments WHERE invoice_id = :id"), {"id": UUID(invoice["id"])})
    return [dict(r) for r in rows.mappings()]

  async def settle_concurrently(self, invoice: dict[str, Any]) -> None:
    await self.session.execute(
      text("UPDATE invoices SET status = 'paid', paid_amount = total, remaining_amount = 0 WHERE id = :id"), {"id": UUID(invoice["id"])}
    )

  async def pay_concurrently(self, invoice: dict[str, Any], paid: int) -> None:
    await self.session.execute(
      text("UPDATE invoices SET status = 'partially_paid', paid_amount = :p, remaining_amount = total - :p WHERE id = :id"),
      {"id": UUID(invoice["id"]), "p": Decimal(paid)},
    )

  def paid_events(self) -> list[Any]:
    return [e for e in self.events if e.type == "invoice.paid"]


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, company, user, await insert_period(session, company, user.id))

  async def posted() -> dict[str, Any]:
    entry = {"id": await world.voucher()}
    world.posted_ids.append(entry["id"])
    if world.during_booking is not None:
      await world.during_booking()
    return entry

  async def payment(*args: Any) -> Any:
    world.payment_calls.append(args)
    return await posted() if world.payment_result == "post" else None

  async def cash(*args: Any) -> Any:
    world.cash_calls.append(args)
    return await posted()

  async def partial(*args: Any) -> Any:
    world.partial_calls.append(args)
    return await posted() if world.payment_result == "post" else None

  async def check_prior(_session: Any, *args: Any) -> dict[str, Any]:
    world.prior_checks.append(args)
    return world.prior_result

  async def record_bypass(_session: Any, **kwargs: Any) -> None:
    world.bypasses.append(kwargs)

  async def create(_session: Any, company_id: Any, user_id: Any, entry_input: dict[str, Any], *rest: Any, **kw: Any) -> Any:
    world.created.append(entry_input)
    return await posted()

  async def find_fiscal_period(_session: Any, company_id: Any, on: str) -> str:
    return "fp-1"

  async def cancel(_session: Any, company_id: Any, user_id: Any, journal_entry_id: str, explanation: str) -> None:
    world.cancelled.append((company_id, user_id, journal_entry_id, explanation))

  async def clear(_session: Any, company_id: Any, kind: str, invoice_id: Any, options: Any = None) -> None:
    world.cleared.append((company_id, kind, invoice_id))

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> None:
    world.events.append(evt)

  monkeypatch.setattr(invoice_entries, "create_invoice_payment_journal_entry", payment)
  monkeypatch.setattr(invoice_entries, "create_invoice_cash_entry", cash)
  monkeypatch.setattr(invoice_entries, "create_invoice_cash_partial_entry", partial)
  monkeypatch.setattr(invoice_entries, "check_prior_cash_recognition", check_prior)
  monkeypatch.setattr(settle_module, "record_invoice_duplicate_guard_bypass", record_bypass)
  monkeypatch.setattr(engine, "create_journal_entry", create)
  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(settle_module, "cancel_orphaned_payment_entry", cancel)
  monkeypatch.setattr(settle_module, "clear_settled_invoice_suggestions", clear)
  monkeypatch.setattr(event_bus, "emit", emit)
  return world


async def settle(w: World, invoice: dict[str, Any], **params: Any) -> dict[str, Any]:
  """BASE_PARAMS: 1 250 in the invoice currency on 2026-07-12, faktureringsmetoden, aktiebolag."""
  base: dict[str, Any] = {
    "payment_amount_in_invoice_currency": 1250,
    "payment_date": "2026-07-12",
    "accounting_method": "accrual",
    "entity_type": "aktiebolag",
    "settlement_account_number": "1930",
  }
  return await settle_invoice_payment(w.session, w.company, w.user.id, invoice=invoice, **{**base, **params})


def custom(*specs: tuple[str, Any, Any]) -> list[dict[str, Any]]:
  return [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in specs]


def no_voucher_helper_called(w: World) -> bool:
  return w.payment_calls == [] and w.cash_calls == [] and w.partial_calls == [] and w.created == []


class TestSettleInvoicePayment:
  async def test_rejects_credit_notes_before_creating_a_journal_entry_or_updating_state(self, w: World) -> None:
    original = await w.invoice(invoice_number="F-1000")
    invoice = await w.invoice(credited_invoice_id=UUID(original["id"]))
    assert await settle(w, invoice) == {"ok": False, "code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "credit_note"}}
    assert no_voucher_helper_called(w)
    assert (await w.invoice_row(invoice))["status"] == "sent"

  # The doors are thin on purpose: a door that forgets to ask still gets the answer.
  @pytest.mark.parametrize(
    ("columns", "payment_date", "code"),
    [
      pytest.param({"document_type": "quote"}, "2026-03-30", "INVOICE_QUOTE_NOT_PAYABLE", id="a quote"),
      pytest.param({"document_type": "delivery_note"}, "2026-03-30", "INVOICE_PAID_NOT_PAYABLE", id="a följesedel"),
      pytest.param({"status": "paid"}, "2026-03-30", "INVOICE_PAID_NOT_PAYABLE", id="a paid invoice"),
      pytest.param({}, "2099-01-01", "PAYMENT_DATE_IN_FUTURE", id="a payment date ahead of today"),
    ],
  )
  async def test_refuses_what_a_door_did_not_ask_before_anything_is_written(self, w: World, columns: dict[str, Any], payment_date: str, code: str) -> None:
    invoice = await w.invoice(**columns)
    result = await settle(w, invoice, payment_date=payment_date)
    assert (result["ok"], result["code"]) == (False, code)
    assert no_voucher_helper_called(w)
    assert await w.payment_rows(invoice) == []
    assert (await w.invoice_row(invoice))["paid_amount"] == 0

  async def test_refuses_an_invoice_with_an_active_credit_note_whichever_door_came(self, w: World) -> None:
    invoice = await w.invoice()
    await w.invoice(invoice_number="K-1", status="draft", credited_invoice_id=UUID(invoice["id"]))
    result = await settle(w, invoice, payment_source="collections")
    assert result == {"ok": False, "code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "active_credit_note"}}
    assert no_voucher_helper_called(w)

  async def test_records_an_overridden_duplicate_guard_with_the_voucher_it_produced_on_every_door(self, w: World) -> None:
    invoice = await w.invoice()
    actor = {"user_id": str(w.user.id), "actor_type": "user"}
    result = await settle(w, invoice, settlement_account_number="1931", duplicate_guard_bypass=actor)
    assert result["ok"] is True
    [bypass] = w.bypasses
    assert {k: bypass["invoice"][k] for k in ("id", "invoice_number", "customer_name")} == {
      "id": invoice["id"],
      "invoice_number": "F-1001",
      "customer_name": "Kund AB",
    }
    assert {k: v for k, v in bypass.items() if k != "invoice"} == {
      "company_id": w.company,
      "payment_amount": 1250,
      "payment_date": "2026-07-12",
      "payment_account": "1931",
      "journal_entry_id": w.posted_ids[0],
      "actor": actor,
    }

  async def test_books_via_the_payment_entry_and_forwards_the_settlement_account(self, w: World) -> None:
    invoice = await w.invoice(journal_entry_id=UUID(await w.voucher()))
    result = await settle(w, invoice, settlement_account_number="1686")
    assert (result["ok"], result["newStatus"]) == (True, "paid")
    [args] = w.payment_calls
    # carried_sek: a whole-kronor SEK invoice clears its remainder, so the ledger says nothing.
    assert args[1:-1] == (w.company, w.user.id, {**invoice, "carried_sek": None}, "2026-07-12", None, "Kund AB", None, "1686", None)
    # What the door saw, for the posting port: a person's statement, and the debt settled.
    assert args[-1]() == {"link_basis": {"link_basis": "user_created", "link_evidence": None}, "settled_amount": 1250}
    assert result["journalEntryId"] == str((await w.payment_rows(invoice))[0]["journal_entry_id"])

  async def test_uses_the_cash_entry_for_unbooked_kontantmetoden_invoices(self, w: World) -> None:
    invoice = await w.invoice()
    result = await settle(w, invoice, accounting_method="cash", settlement_account_number="1686")
    assert result["ok"] is True
    [args] = w.cash_calls
    assert args[1:10] == (w.company, w.user.id, invoice, "2026-07-12", "aktiebolag", "Kund AB", "1686", None, None)
    assert args[11] == {"deferDeductionShare": True}
    assert w.payment_calls == []

  async def test_absorbs_a_sub_krona_oresavrundning_overshoot_on_sek_custom_lines(self, w: World) -> None:
    # Invoice total 1234.75, PDF "Att betala" 1235.00: the customer pays the rounded amount, 3740 carries the residual.
    invoice = await w.invoice(total=Decimal("1234.75"), remaining_amount=Decimal("1234.75"), journal_entry_id=await w.registration(1234.75))
    result = await settle(w, invoice, payment_amount_in_invoice_currency=1235, custom_lines=custom(("1930", 1235, 0), ("1510", 0, 1234.75), ("3740", 0, 0.25)))
    assert {k: result[k] for k in ("ok", "newStatus", "newPaidAmount", "newRemaining")} == {
      "ok": True,
      "newStatus": "paid",
      "newPaidAmount": 1234.75,
      "newRemaining": 0,
    }
    [created] = w.created
    assert created["fiscal_period_id"] == "fp-1"
    assert result["journalEntryId"] == str((await w.payment_rows(invoice))[0]["journal_entry_id"])

  async def test_keeps_a_sub_krona_short_partial_without_a_3740_line_partially_paid(self, w: World) -> None:
    # Deliberate partial: both legs lowered, no 3740. Absorbing would flip the invoice to paid while 1510 keeps 0.75.
    invoice = await w.invoice(total=Decimal("1234.75"), remaining_amount=Decimal("1234.75"), journal_entry_id=await w.registration(1234.75))
    result = await settle(w, invoice, payment_amount_in_invoice_currency=1234, custom_lines=custom(("1930", 1234, 0), ("1510", 0, 1234)))
    assert {k: result[k] for k in ("ok", "newStatus", "newPaidAmount", "newRemaining")} == {
      "ok": True,
      "newStatus": "partially_paid",
      "newPaidAmount": 1234,
      "newRemaining": 0.75,
    }

  async def test_settles_in_full_when_the_issue_verifikat_booked_the_oresavrundning_and_the_lines_clear_what_1510_carries(self, w: World) -> None:
    # The issue verifikat put 1510 at the rounded 1235 and Cr 3740 0.25.
    invoice = await w.invoice(total=Decimal("1234.75"), remaining_amount=Decimal("1234.75"), journal_entry_id=await w.registration(1235))
    result = await settle(w, invoice, payment_amount_in_invoice_currency=1235, custom_lines=custom(("1930", 1235, 0), ("1510", 0, 1235)))
    assert {k: result[k] for k in ("ok", "newStatus", "newPaidAmount", "newRemaining", "journalEntryId")} == {
      "ok": True,
      "newStatus": "paid",
      "newPaidAmount": 1234.75,
      "newRemaining": 0,
      "journalEntryId": w.posted_ids[0],
    }

  @pytest.mark.parametrize(
    ("total", "left"),
    [
      pytest.param(999.75, 0.25, id="rounded up, lines at the reskontra figure"),
      pytest.param(1000.4, -0.4, id="rounded down, lines at the öre total"),
    ],
  )
  async def test_refuses_lines_that_settle_in_full_but_leave_ore_on_1510_booking_nothing(self, w: World, total: float, left: float) -> None:
    # 1510 carries the rounded "Att betala".
    amount = Decimal(str(total))
    invoice = await w.invoice(total=amount, remaining_amount=amount, journal_entry_id=await w.registration(1000))
    result = await settle(w, invoice, payment_amount_in_invoice_currency=total, custom_lines=custom(("1930", total, 0), ("1510", 0, total)))
    assert result == {"ok": False, "code": "INVOICE_PAID_ORE_LEFT", "details": {"carried": 1000, "cleared": amount, "left": Decimal(str(left))}}
    assert w.created == []
    assert await w.payment_rows(invoice) == []
    assert (await w.invoice_row(invoice))["status"] == "sent"

  async def test_rejects_a_sub_krona_custom_line_overshoot_without_a_3740_line(self, w: World) -> None:
    invoice = await w.invoice(total=Decimal("1234.75"), remaining_amount=Decimal("1234.75"))
    result = await settle(w, invoice, payment_amount_in_invoice_currency=1235.25, custom_lines=custom(("1930", 1235.25, 0), ("1510", 0, 1235.25)))
    assert (result["ok"], result["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")
    assert w.created == []

  async def test_rejects_a_custom_line_overshoot_beyond_the_ore_band(self, w: World) -> None:
    invoice = await w.invoice(total=Decimal("1234.75"), remaining_amount=Decimal("1234.75"))
    result = await settle(w, invoice, payment_amount_in_invoice_currency=1236, custom_lines=custom(("1930", 1236, 0), ("1510", 0, 1236)))
    assert (result["ok"], result["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")
    assert w.created == []

  async def test_does_not_absorb_ore_overshoot_for_non_sek_invoices(self, w: World) -> None:
    invoice = await w.invoice(total=100, remaining_amount=100, currency="EUR")
    result = await settle(w, invoice, payment_amount_in_invoice_currency=100.25, custom_lines=custom(("1930", 100.25, 0), ("1510", 0, 100.25)))
    assert (result["ok"], result["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")

  async def test_rejects_overpayment_before_creating_any_journal_entry(self, w: World) -> None:
    invoice = await w.invoice()
    result = await settle(w, invoice, payment_amount_in_invoice_currency=9999)
    assert (result["ok"], result["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")
    assert w.payment_calls == []

  async def test_fails_closed_when_no_journal_entry_is_produced(self, w: World) -> None:
    w.payment_result = None
    invoice = await w.invoice()
    result = await settle(w, invoice)
    assert (result["ok"], result["code"]) == (False, "INVOICE_PAID_BOOK_FAILED")
    assert (await w.invoice_row(invoice))["status"] == "sent"

  async def test_cancels_the_orphaned_voucher_when_the_cas_update_loses_the_race(self, w: World) -> None:
    invoice = await w.invoice()
    w.during_booking = lambda: w.settle_concurrently(invoice)
    result = await settle(w, invoice)
    assert (result["ok"], result["code"]) == (False, "INVOICE_PAID_RACE")
    [(company_id, user_id, journal_entry_id, explanation)] = w.cancelled
    assert (company_id, user_id, [journal_entry_id]) == (w.company, w.user.id, w.posted_ids)
    assert isinstance(explanation, str)

  async def test_retires_the_settled_invoice_suggestions_when_the_invoice_reaches_paid(self, w: World) -> None:
    # Issue #1259: a fully settled invoice must not keep sibling transactions pointing at it as a match suggestion.
    invoice = await w.invoice()
    result = await settle(w, invoice)
    assert (result["ok"], result["newStatus"]) == (True, "paid")
    assert w.cleared == [(w.company, "invoice", invoice["id"])]

  async def test_leaves_the_suggestions_alone_on_a_partial_payment_the_invoice_is_still_matchable(self, w: World) -> None:
    invoice = await w.invoice()
    result = await settle(w, invoice, payment_amount_in_invoice_currency=500)
    assert (result["ok"], result["newStatus"]) == (True, "partially_paid")
    assert w.cleared == []

  async def test_does_not_emit_invoice_paid_for_a_partial_payment_money_is_still_owed(self, w: World) -> None:
    invoice = await w.invoice()
    result = await settle(w, invoice, payment_amount_in_invoice_currency=500)
    assert (result["ok"], result["newStatus"]) == (True, "partially_paid")
    assert w.paid_events() == []

  async def test_emits_invoice_paid_with_the_settled_state(self, w: World) -> None:
    invoice = await w.invoice()
    await settle(w, invoice)
    [paid] = w.paid_events()
    payload = paid.payload
    assert (payload.company_id, payload.payment_amount) == (str(w.company), 1250)
    assert (payload.invoice["id"], payload.invoice["status"], payload.invoice["paid_at"]) == (invoice["id"], "paid", "2026-07-12T12:00:00Z")
    assert (await w.invoice_row(invoice))["paid_at"] == datetime(2026, 7, 12, 12, tzinfo=UTC)


def booked_lines(installment: dict[str, Any]) -> list[tuple[str, Any, Any]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in installment["lines"]]


class TestKontantmetodenPartialPaymentsSwitchUnset:
  """Off is the behaviour before the pro-rata rule: refused with the same details, nothing booked, and the whole payment's
  update as it was."""

  @pytest.fixture(autouse=True)
  def _off(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CASH_PARTIAL_PAYMENTS_ENABLED", "")

  async def test_refuses_a_first_part_payment_exactly_as_before_booking_nothing(self, w: World) -> None:
    invoice = await w.invoice()
    result = await settle(
      w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=500, settlement_account_number="1689", payment_source="collections"
    )
    assert result == {
      "ok": False,
      "code": "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED",
      "details": {"reason": "partial_payment", "payment_amount": 500, "paid_amount": 0, "invoice_total": 1250},
    }
    assert no_voucher_helper_called(w)
    assert await w.payment_rows(invoice) == []
    assert (await w.invoice_row(invoice))["status"] == "sent"

  async def test_refuses_the_completion_of_an_earlier_part_payment_without_reading_the_ledger(self, w: World) -> None:
    invoice = await w.invoice(status="partially_paid", remaining_amount=750, paid_amount=500)
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=750, payment_source="stripe")
    assert result == {
      "ok": False,
      "code": "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED",
      "details": {"reason": "previously_partially_paid", "payment_amount": 750, "paid_amount": 500, "invoice_total": 1250},
    }
    assert w.prior_checks == []
    assert no_voucher_helper_called(w)

  async def test_books_a_whole_payment_with_the_whole_invoice_entry_and_the_update_it_always_had(self, w: World) -> None:
    invoice = await w.invoice()
    # The update looks at the status alone: a paid_amount moved meanwhile does not stop it.
    w.during_booking = lambda: w.pay_concurrently(invoice, 500)
    result = await settle(w, invoice, accounting_method="cash")
    assert (result["ok"], result["newStatus"], result["journalEntryId"]) == (True, "paid", w.posted_ids[0])
    assert (len(w.cash_calls), w.partial_calls) == (1, [])


class TestKontantmetodenPartialPaymentsSwitchSet:
  """A never-booked invoice is booked one pro-rata installment at a time (build_invoice_cash_partial_lines), never with the
  whole-invoice cash entry against a smaller receipt. 1 000 + 250 moms = 1 250 (the builder's header fallback)."""

  @pytest.fixture(autouse=True)
  def _on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CASH_PARTIAL_PAYMENTS_ENABLED", "1")

  async def test_keeps_a_kontantfaktura_under_faktureringsmetoden_full_amount_only(self, w: World) -> None:
    result = await settle(w, await w.invoice(), payment_amount_in_invoice_currency=500, recognize_sale_at_payment=True)
    assert (result["ok"], result["code"]) == (False, "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED")
    assert "unsupported" not in result["details"]
    assert no_voucher_helper_called(w)

  async def test_books_a_first_installment_pro_rata_never_the_whole_invoice_entry(self, w: World) -> None:
    invoice = await w.invoice()
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=500, settlement_account_number="1689")
    assert {k: result[k] for k in ("ok", "newStatus", "newPaidAmount", "journalEntryId")} == {
      "ok": True,
      "newStatus": "partially_paid",
      "newPaidAmount": 500,
      "journalEntryId": w.posted_ids[0],
    }
    [args] = w.partial_calls
    assert args[1:4] == (w.company, w.user.id, invoice["id"])
    assert args[4]["description"] == "Kontant delbetalning kundfaktura F-1001, Kund AB"
    assert booked_lines(args[4]) == [("1689", 500, 0), ("3001", 0, 400), ("2611", 0, 100)]
    assert args[5] == "2026-07-12"
    assert callable(args[6])
    # Nothing was paid before, so there is nothing in the ledger to check.
    assert w.prior_checks == []
    assert w.cash_calls == []
    [row] = await w.payment_rows(invoice)
    assert (row["amount"], str(row["journal_entry_id"])) == (500, w.posted_ids[0])
    stored = await w.invoice_row(invoice)
    assert (stored["status"], stored["paid_amount"], stored["remaining_amount"]) == ("partially_paid", 500, 750)

  async def test_a_first_installment_only_lands_if_no_other_payment_got_there_first(self, w: World) -> None:
    # The TS pinned the CAS filter of the case above: the share was computed from paid_amount 0.
    invoice = await w.invoice()
    w.during_booking = lambda: w.pay_concurrently(invoice, 250)
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=500)
    assert result == {"ok": False, "code": "INVOICE_PAID_RACE"}

  @pytest.mark.parametrize("prior_paid", [None, 0])
  async def test_an_unpaid_invoice_with_or_without_a_stored_paid_amount_takes_its_first_installment(self, w: World, prior_paid: int | None) -> None:
    invoice = await w.invoice(paid_amount=prior_paid)
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=500)
    assert (result["ok"], result["newStatus"]) == (True, "partially_paid")

  async def test_loses_the_race_when_another_payment_moved_paid_amount_cancelling_its_voucher(self, w: World) -> None:
    invoice = await w.invoice(status="partially_paid", remaining_amount=750, paid_amount=500)
    w.during_booking = lambda: w.pay_concurrently(invoice, 600)
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=250)
    assert result == {"ok": False, "code": "INVOICE_PAID_RACE"}
    assert await w.payment_rows(invoice) == []
    assert [c[:3] for c in w.cancelled] == [(w.company, w.user.id, w.posted_ids[0])]

  async def test_guards_a_whole_cash_payment_on_an_unpaid_invoice_the_same_way(self, w: World) -> None:
    # An installment that landed between the read and this update has already recognised part of the invoice: the whole
    # entry must lose the race, not book the same revenue and moms a second time.
    invoice = await w.invoice()
    w.during_booking = lambda: w.pay_concurrently(invoice, 500)
    result = await settle(w, invoice, accounting_method="cash")
    assert len(w.cash_calls) == 1
    assert result == {"ok": False, "code": "INVOICE_PAID_RACE"}
    assert [c[:3] for c in w.cancelled] == [(w.company, w.user.id, w.posted_ids[0])]

  async def test_leaves_the_cas_of_a_payment_that_clears_a_booked_fordran_as_it_was(self, w: World) -> None:
    invoice = await w.invoice(journal_entry_id=await w.registration(1250))
    w.during_booking = lambda: w.pay_concurrently(invoice, 250)
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=500)
    assert result["ok"] is True
    assert len(w.payment_calls) == 1

  async def test_completes_a_part_paid_invoice_with_the_rest_once_the_ledger_shows_the_earlier_installment(self, w: World) -> None:
    invoice = await w.invoice(status="partially_paid", remaining_amount=750, paid_amount=500)
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=750)
    assert {k: result[k] for k in ("ok", "newStatus", "newPaidAmount", "newRemaining")} == {
      "ok": True,
      "newStatus": "paid",
      "newPaidAmount": 1250,
      "newRemaining": 0,
    }
    assert w.prior_checks == [(w.company, invoice["id"], 500, {"3001": 400, "2611": 100})]
    [args] = w.partial_calls
    assert args[4]["description"] == "Kontant slutbetalning kundfaktura F-1001, Kund AB"
    assert booked_lines(args[4]) == [("1930", 750, 0), ("3001", 0, 600), ("2611", 0, 150)]
    assert w.cash_calls == []

  async def test_refuses_the_next_installment_when_the_earlier_ones_are_not_pro_rata_in_the_ledger(self, w: World) -> None:
    # E.g. a payment from before the guard that booked the whole invoice on its first installment: booking the rest would
    # count it twice.
    accounts = [{"account": "3001", "expected": 400, "booked": 1000}]
    w.prior_result = {"ok": False, "reason": "prior_payments_not_pro_rata", "details": {"accounts": accounts}}
    invoice = await w.invoice(status="partially_paid", remaining_amount=750, paid_amount=500)
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=750)
    assert (result["ok"], result["code"]) == (False, "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED")
    assert {k: result["details"][k] for k in ("reason", "unsupported", "accounts")} == {
      "reason": "previously_partially_paid",
      "unsupported": "prior_payments_not_pro_rata",
      "accounts": accounts,
    }
    assert no_voucher_helper_called(w)
    assert await w.payment_rows(invoice) == []
    assert (await w.invoice_row(invoice))["paid_amount"] == 500

  async def test_still_refuses_a_partial_with_custom_lines_they_carry_the_whole_invoice_shape(self, w: World) -> None:
    lines = custom(("1930", 500, 0), ("3001", 0, 400), ("2611", 0, 100))
    result = await settle(w, await w.invoice(), accounting_method="cash", payment_amount_in_invoice_currency=500, custom_lines=lines)
    assert (result["code"], result["details"]["reason"], result["details"]["unsupported"]) == (
      "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED",
      "partial_payment",
      "custom_lines",
    )
    assert no_voucher_helper_called(w)

  @pytest.mark.parametrize(
    ("columns", "unsupported"),
    [
      pytest.param({"deduction_total": 300, "remaining_amount": 950}, "tax_deduction", id="a ROT/RUT invoice"),
      pytest.param({"currency": "EUR", "exchange_rate": Decimal("11.5")}, "foreign_currency", id="a foreign-currency invoice"),
      pytest.param({"subtotal": 900}, "lines_do_not_match_total", id="lines that do not add up to the total"),
    ],
  )
  async def test_still_refuses_a_partial_the_builder_cannot_split(self, w: World, columns: dict[str, Any], unsupported: str) -> None:
    result = await settle(w, await w.invoice(**columns), accounting_method="cash", payment_amount_in_invoice_currency=500)
    assert (result["code"], result["details"]["reason"], result["details"]["unsupported"]) == (
      "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED",
      "partial_payment",
      unsupported,
    )
    assert no_voucher_helper_called(w)

  async def test_refuses_when_remaining_amount_and_paid_amount_disagree_on_what_is_owed(self, w: World) -> None:
    # The plan reads remaining_amount (500: this payment settles), the builder total minus paid_amount (750: it does not).
    # Flipping the invoice to paid would leave the rest unrecognised for good.
    invoice = await w.invoice(status="partially_paid", remaining_amount=500, paid_amount=500)
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=500)
    assert (result["code"], result["details"]["unsupported"]) == ("INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED", "remaining_mismatch")
    assert no_voucher_helper_called(w)

  async def test_fails_closed_when_no_open_period_takes_the_installment(self, w: World) -> None:
    w.payment_result = None
    invoice = await w.invoice()
    result = await settle(w, invoice, accounting_method="cash", payment_amount_in_invoice_currency=500)
    assert result == {"ok": False, "code": "INVOICE_PAID_BOOK_FAILED", "details": {"reason": "no_journal_entry_created"}}
    assert len(w.partial_calls) == 1
    assert await w.payment_rows(invoice) == []
    assert (await w.invoice_row(invoice))["status"] == "sent"


class TestInvoicePaymentsRow:
  """Issue #2019: the manual and Stripe flows never wrote the AR sub-ledger row, so the kontantmetod cut-off (which
  reads invoice_payments only) booked a paid invoice as a fordran with vilande moms at bokslut."""

  async def test_records_the_payment_in_the_sub_ledger_with_the_voucher_and_no_bank_transaction(self, w: World) -> None:
    invoice = await w.invoice(journal_entry_id=UUID(await w.voucher()), exchange_rate=1)
    result = await settle(w, invoice)
    assert (result["ok"], result["newStatus"]) == (True, "paid")
    [row] = await w.payment_rows(invoice)
    assert {
      k: row[k]
      for k in (
        *("user_id", "company_id", "invoice_id", "payment_date", "amount", "currency", "exchange_rate", "journal_entry_id", "transaction_id"),
        *("notes", "source", "external_ref", "link_basis", "link_evidence"),
      )
    } == {
      "user_id": w.user.id,
      "company_id": w.company,
      "invoice_id": UUID(invoice["id"]),
      "payment_date": date(2026, 7, 12),
      "amount": Decimal(1250),
      "currency": "SEK",
      "exchange_rate": Decimal(1),
      "journal_entry_id": UUID(result["journalEntryId"]),
      "transaction_id": None,
      "notes": None,
      "source": None,
      "external_ref": None,
      # "Markera som betald": the payment voucher was created from the person's statement.
      "link_basis": "user_created",
      "link_evidence": None,
    }
    assert w.cancelled == []

  async def test_carries_the_payment_source_and_outside_reference_to_the_row(self, w: World) -> None:
    invoice = await w.invoice(journal_entry_id=UUID(await w.voucher()), exchange_rate=1)
    await settle(w, invoice, payment_source="stripe", external_ref="evt_123")
    [row] = await w.payment_rows(invoice)
    # A payment sync pairs nothing by choice: system_derived, with its reference.
    assert (row["source"], row["external_ref"], row["link_basis"], row["link_evidence"]) == (
      "stripe",
      "evt_123",
      "system_derived",
      {"source_system": "stripe", "reference": "evt_123"},
    )

  async def test_clears_what_1510_carries_on_a_foreign_invoice_read_as_the_entry_books(self, w: World) -> None:
    total = Decimal("176.7")
    # 176.70 EUR at 11.123 is 1 965.43; the issue verifikat's rows rounded to 1 965.44.
    invoice = await w.invoice(
      total=total, remaining_amount=total, currency="EUR", exchange_rate=Decimal("11.123"), journal_entry_id=await w.registration(1965.44)
    )
    result = await settle(w, invoice, payment_amount_in_invoice_currency=176.7)
    assert result["ok"] is True
    [args] = w.payment_calls
    assert args[3]["carried_sek"] == Decimal("1965.44")

  async def test_stores_a_partial_in_invoice_currency_not_the_sek_line_total(self, w: World) -> None:
    invoice = await w.invoice(total=1000, remaining_amount=1000, currency="EUR", exchange_rate=Decimal("11.5"), journal_entry_id=UUID(await w.voucher()))
    result = await settle(w, invoice, payment_amount_in_invoice_currency=400)
    assert {k: result[k] for k in ("ok", "newStatus", "newRemaining")} == {"ok": True, "newStatus": "partially_paid", "newRemaining": 600}
    [row] = await w.payment_rows(invoice)
    assert (row["amount"], row["currency"], row["exchange_rate"], row["transaction_id"]) == (Decimal(400), "EUR", Decimal("11.5"), None)

  async def test_writes_the_row_before_the_cas_update_so_the_invoice_never_reaches_paid_without_it(self, w: World) -> None:
    invoice = await w.invoice()
    async with refuse(w.session, "invoice_payments", "INSERT", message="rls"):
      result = await settle(w, invoice)
    assert result == {"ok": False, "code": "INVOICE_PAID_BOOK_FAILED", "details": {"reason": "payment_row_insert_failed", "error": "rls"}}
    assert [c[2] for c in w.cancelled] == w.posted_ids
    # The update never ran.
    assert (await w.invoice_row(invoice))["status"] == "sent"

  async def test_removes_the_row_together_with_the_voucher_when_the_cas_update_loses_the_race(self, w: World) -> None:
    invoice = await w.invoice()
    w.during_booking = lambda: w.settle_concurrently(invoice)
    result = await settle(w, invoice)
    assert (result["ok"], result["code"]) == (False, "INVOICE_PAID_RACE")
    assert await w.payment_rows(invoice) == []
    assert len(w.cancelled) == 1

  @pytest.mark.parametrize("update_fails", [False, True], ids=["the CAS update loses the race", "the invoice update fails"])
  async def test_cancels_the_voucher_before_it_removes_the_row(self, w: World, monkeypatch: pytest.MonkeyPatch, update_fails: bool) -> None:
    # A row the collections provider collected may only go once its voucher is cancelled (block_delete_collected_payment),
    # so here the real cancel runs.
    invoice = await w.invoice()
    rows_when_cancelled: list[int] = []

    async def cancel(*args: Any) -> bool:
      rows_when_cancelled.append(len(await w.payment_rows(invoice)))
      return await cancel_orphaned_payment_entry(*args)

    monkeypatch.setattr(settle_module, "cancel_orphaned_payment_entry", cancel)
    collections = {"payment_source": "collections", "external_ref": "pay-1"}
    if update_fails:
      async with refuse(w.session, "invoices", "UPDATE", message="update failed"):
        await settle(w, invoice, **collections)
    else:
      w.during_booking = lambda: w.settle_concurrently(invoice)
      await settle(w, invoice, **collections)
    assert rows_when_cancelled == [1]
    assert await w.payment_rows(invoice) == []

  async def test_removes_the_row_when_the_invoice_update_itself_fails(self, w: World) -> None:
    invoice = await w.invoice()
    async with refuse(w.session, "invoices", "UPDATE", message="update failed"):
      result = await settle(w, invoice)
    assert (result["ok"], result["code"]) == (False, "UPDATE_FAILED")
    assert await w.payment_rows(invoice) == []
    assert len(w.cancelled) == 1

  async def test_skips_the_sub_ledger_for_non_invoice_document_types(self, w: World) -> None:
    invoice = await w.invoice(document_type="proforma", invoice_number=f"PF-{uuid4().hex[:6]}")
    result = await settle(w, invoice)
    assert (result["ok"], result["journalEntryId"]) == (True, None)
    assert await w.payment_rows(invoice) == []
    assert no_voucher_helper_called(w)


class TestCarriedInvoiceUnderKontantmetoden:
  """kontantmetod-carried-routing.test.ts, settleInvoicePayment (2): an invoice carried over a kontantmetod year end is
  linked to its year_end verifikat, so its payment clears 1510."""

  @pytest.fixture(autouse=True)
  def _dated_ahead(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # These books are dated ahead of the suite's clock; the date rule has its own tests.
    monkeypatch.setattr(invoice_payable, "future_payment_date_refusal", lambda *_args, **_kwargs: None)

  async def test_clears_1510_through_the_payment_entry_never_the_revenue_and_moms_cash_entry(self, w: World) -> None:
    invoice = await w.invoice(journal_entry_id=UUID(await w.voucher()))
    result = await settle(w, invoice, accounting_method="cash", payment_date="2027-02-10")
    assert (result["ok"], result["newStatus"], result["journalEntryId"]) == (True, "paid", w.posted_ids[0])
    assert len(w.payment_calls) == 1
    assert w.cash_calls == []
    # The clearing's source type: invoice_paid, never invoice_cash_payment (the database refuses that one for a carried invoice).
    assert resolve_invoice_payment_source_type(invoice_already_booked=True, accounting_method="cash") == "invoice_paid"

  async def test_allows_a_partial_payment_the_carry_holds_the_receivable_to_clear_in_parts(self, w: World) -> None:
    invoice = await w.invoice(journal_entry_id=UUID(await w.voucher()))
    result = await settle(w, invoice, accounting_method="cash", payment_date="2027-01-20", payment_amount_in_invoice_currency=500)
    assert (result["ok"], result["newStatus"]) == (True, "partially_paid")
    assert w.cash_calls == []
    assert cash_partial_block_reason(invoice_already_booked=True, accounting_method="cash", prior_paid_amount=500, pays_remaining_in_full=False) is None
