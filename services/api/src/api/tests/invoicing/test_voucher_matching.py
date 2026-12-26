"""src/lib/invoices/__tests__/voucher-matching.test.ts (at f55bc8614 by invoicing.delta.13):
validate_voucher_for_invoice_link, find_matching_vouchers_for_invoice (with its period_locked flag) and the
link_invoice_to_voucher wrapper, on both accounting methods.

The TS queued Supabase answers; here the invoices, vouchers, settings and payment rows are inserted. A queued
`{ accounting_method }` is the company_settings row; a queued `{ error }` on a read is a statement that raises. The
queued vouchers did not balance (a lone 1510 credit), which posting refuses: each gets a balancing line on an account
outside the matched range. The link tests run the real link_invoice_to_voucher RPC where the TS mocked its jsonb
answer; the suggestion clearing, the PDF anchoring and the event bus are recorded as the TS mocked or spied them.
"""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.events.bus import event_bus
from api.invoices import voucher_matching as vm
from api.invoices.voucher_matching import find_matching_vouchers_for_invoice, link_invoice_to_voucher, validate_voucher_for_invoice_link
from api.models.user import User
from api.tests.banking.session_sharing_world import failing_reads
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.invoicing.conftest import insert_invoice, insert_items, invoice_row, refuse, upsert_settings
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ITEM = {"description": "Konsult", "quantity": 1, "unit": "st", "unit_price": 800, "line_total": 800, "vat_rate": 25, "vat_amount": 200}


def failing(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, fragment: str) -> None:
  """A statement containing `fragment` raises, as a queued `{ error }` answered that read."""
  real = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if fragment in str(statement):
      raise DBAPIError(str(statement), {}, Exception("db error"))
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)


async def cash_method(session: AsyncSession, company: UUID, user: User) -> None:
  await upsert_settings(session, company, user.id, accounting_method="cash")


async def invoice(session: AsyncSession, company: UUID, user: User, **columns: Any) -> dict[str, Any]:
  """makeInvoice({ remaining_amount: 1000, total: 1000, currency: 'SEK' }), sent."""
  values = {
    "status": "sent",
    "invoice_number": "F-1",
    "subtotal": 800,
    "vat_amount": 200,
    "total": 1000,
    "paid_amount": 0,
    "remaining_amount": 1000,
    "due_date": date(2026, 5, 1),
    **columns,
  }
  return await invoice_row(session, await insert_invoice(session, company, user.id, **values))


async def voucher(
  session: AsyncSession,
  company: UUID,
  user: User,
  lines: Sequence[tuple[str, Any, Any]],
  *,
  status: str = "posted",
  description: str = "",
  entry_date: date = date(2026, 5, 1),
  period: UUID | None = None,
  number: int | None = None,
) -> UUID:
  period = period or await insert_period(session, company, user.id)
  entry, _ = await insert_entry(session, company, user.id, period, lines, status=status, description=description, entry_date=entry_date, voucher_number=number)
  return entry


class TestValidateVoucherForInvoiceLink:
  async def test_rejects_when_the_invoice_has_nothing_remaining(self, session: AsyncSession, company: UUID) -> None:
    paid = {"id": str(uuid4()), "remaining_amount": 0, "paid_amount": 1000, "total": 1000, "currency": "SEK"}
    result = await validate_voucher_for_invoice_link(session, company, paid, str(uuid4()))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_INVOICE_FULLY_PAID")

  @pytest.mark.parametrize(
    "amounts",
    [
      pytest.param({"total": 25000, "paid_amount": 17500, "remaining_amount": 0}, id="a paid ROT invoice: the rest is Skatteverket's share"),
      pytest.param({"total": 1000, "paid_amount": 999.99, "remaining_amount": 0}, id="rounding drift across payments"),
    ],
  )
  async def test_rejects_an_invoice_whose_stored_remainder_is_zero(self, session: AsyncSession, company: UUID, amounts: dict[str, Any]) -> None:
    # What an invoice still owes is the stored remaining_amount, never total minus paid_amount.
    result = await validate_voucher_for_invoice_link(session, company, {"id": str(uuid4()), "currency": "SEK", **amounts}, str(uuid4()))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_INVOICE_FULLY_PAID")

  async def test_rejects_when_the_voucher_is_missing(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate_voucher_for_invoice_link(session, company, await invoice(session, company, user), str(uuid4()))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_VOUCHER_NOT_FOUND")

  async def test_rejects_when_the_voucher_is_not_posted(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)], status="draft")
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_NOT_POSTED")

  async def test_rejects_when_the_voucher_has_no_ar_credit_accrual(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("3001", 0, 1000)])
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_NO_AR_CREDIT")

  async def test_cash_method_accepts_the_same_1930_debit_voucher_that_accrual_rejects(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Kontantmetoden books debit 19xx / credit 30xx and never touches 1510, so the matcher keys on the bank/cash debit.
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("3001", 0, 1000)])
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert result.ok
    assert (result.ar_credit_amount, result.payment_amount, result.is_fully_paid) == (1000, 1000, True)

  async def test_cash_method_accepts_a_sale_the_customer_paid_to_the_owner_privately(self, session: AsyncSession, company: UUID, user: User) -> None:
    # crm#1580: an enskild firma books it Dr 2013 / Cr 30xx, the same booking a 1930 receipt is.
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("2013", 1000, 0), ("3308", 0, 1000)])
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.ar_credit_amount, result.is_fully_paid) == (True, 1000, True)

  # #146: on the 19xx side the verifikat must book the invoice's sale or its receivable (voucher_books_sale).
  @pytest.mark.parametrize(
    "lines",
    [
      pytest.param([("2013", 1000, 0), ("1930", 0, 1000)], id="a private withdrawal"),
      pytest.param([("1930", 1000, 0), ("2018", 0, 1000)], id="an owner deposit"),
      pytest.param([("2013", 1000, 0), ("3001", 0, 800), ("1930", 0, 200)], id="a sale next to a withdrawal from the bank"),
    ],
  )
  async def test_cash_method_refuses_a_verifikat_that_books_no_sale(
    self, session: AsyncSession, company: UUID, user: User, lines: list[tuple[str, Any, Any]]
  ) -> None:
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    await insert_items(session, inv["id"], [ITEM])
    entry = await voucher(session, company, user, lines)
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.code, result.details) == (False, "LINK_VOUCHER_NO_SALE", None)
    # Port-only: the RPC judges it the same.
    outcome = await link_invoice_to_voucher(session, user.id, company, invoice_id=str(inv["id"]), journal_entry_id=str(entry))
    assert (outcome.ok, outcome.code) == (False, "LINK_VOUCHER_NO_SALE")

  async def test_cash_method_accepts_a_receivable_booked_elsewhere_and_reads_no_invoice_lines(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])
    with failing_reads(session, monkeypatch, "invoice_items") as item_reads:
      result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.payment_amount, result.is_fully_paid) == (True, 1000, True)
    assert item_reads == []

  async def test_cash_method_accepts_an_outlay_credited_to_the_account_the_invoice_line_posts_to(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    await insert_items(session, inv["id"], [{**ITEM, "revenue_account": "1680"}])
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("3740", 0.4, 0), ("1680", 0, 1000.4)])
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.payment_amount) == (True, 1000)

  async def test_cash_method_answers_db_error_when_the_invoice_lines_cannot_be_read(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("2420", 0, 1000)])
    with failing_reads(session, monkeypatch, "invoice_items"):
      result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_DB_ERROR")

  async def test_cash_method_rejects_when_the_voucher_has_no_bank_cash_debit(self, session: AsyncSession, company: UUID, user: User) -> None:
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    # An AR-clearing voucher (1510 credit): valid on accrual, but on cash there is no 19xx debit so it must not match.
    entry = await voucher(session, company, user, [("1510", 0, 1000), ("3001", 1000, 0)])
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_NO_AR_CREDIT")

  async def test_rejects_when_the_voucher_amount_exceeds_the_remaining(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 5000, 0), ("1510", 0, 5000)])
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING")

  async def test_rejects_when_the_line_currency_does_not_match_the_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await invoice(session, company, user, currency="EUR")
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")

  async def test_rejects_when_the_voucher_is_already_linked_to_this_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])
    await session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :i, DATE '2026-05-01', 1000, 'SEK', :je)
      """),
      {"u": user.id, "c": company, "i": inv["id"], "je": entry},
    )
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_ALREADY_LINKED")

  async def test_returns_ok_with_full_pay_flag_when_amount_equals_remaining(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert result.ok
    assert (result.ar_credit_amount, result.payment_amount, result.is_fully_paid, result.remaining_after) == (1000, 1000, True, 0)

  async def test_returns_ok_with_partial_pay_flag_when_amount_is_less_than_remaining(self, session: AsyncSession, company: UUID, user: User) -> None:
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 400, 0), ("1510", 0, 400)])
    result = await validate_voucher_for_invoice_link(session, company, inv, str(entry))
    assert result.ok
    assert (result.payment_amount, result.is_fully_paid, result.remaining_after) == (400, False, 600)


class TestFindMatchingVouchersForInvoice:
  async def test_returns_empty_when_the_invoice_has_nothing_remaining(self, session: AsyncSession, company: UUID) -> None:
    paid = {"id": str(uuid4()), "remaining_amount": 0, "paid_amount": 1000, "total": 1000, "due_date": "2026-05-01"}
    assert await find_matching_vouchers_for_invoice(session, company, paid) == []

  async def test_returns_empty_when_the_journal_lines_query_errors(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv = await invoice(session, company, user)
    await voucher(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)], description="Betalning faktura F-1")
    failing(session, monkeypatch, "FROM journal_entries")
    assert await find_matching_vouchers_for_invoice(session, company, inv) == []

  async def test_cash_method_surfaces_a_verifikat_that_debits_a_bank_account_no_1510_needed(self, session: AsyncSession, company: UUID, user: User) -> None:
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("3001", 0, 1000)], description="Betalning faktura F-1")
    [candidate] = await find_matching_vouchers_for_invoice(session, company, inv)
    assert candidate["journal_entry_id"] == str(entry)
    assert candidate["ar_credit_amount"] == 1000

  async def test_cash_method_offers_no_private_withdrawal_or_owner_deposit_that_fits_the_amount(self, session: AsyncSession, company: UUID, user: User) -> None:
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    period = await insert_period(session, company, user.id)
    sale = await voucher(session, company, user, [("1930", 1000, 0), ("3001", 0, 1000)], description="Överföring", period=period)
    await voucher(session, company, user, [("1930", 1000, 0), ("2018", 0, 1000)], description="Överföring", period=period)
    await voucher(session, company, user, [("2013", 1000, 0), ("1930", 0, 1000)], description="Överföring", period=period)
    assert [c["journal_entry_id"] for c in await find_matching_vouchers_for_invoice(session, company, inv)] == [str(sale)]

  async def test_cash_method_offers_nothing_when_the_sale_guard_cannot_read_the_lines(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    await voucher(session, company, user, [("1930", 1000, 0), ("3001", 0, 1000)], description="Betalning")
    assert len(await find_matching_vouchers_for_invoice(session, company, inv)) == 1
    # The guard's read of every line; the search's own line read has the FX columns too.
    failing(session, monkeypatch, "account_number, debit_amount, credit_amount FROM journal_entry_lines")
    assert await find_matching_vouchers_for_invoice(session, company, inv) == []

  # Reference matching follows the supplier side (desk crm#64): the invoice number must stand alone as a number in the
  # text, and only an amount that settles the invoice makes it a 0.99 match.
  async def search_cash(self, session: AsyncSession, company: UUID, user: User, description: str, debit: float) -> list[dict[str, Any]]:
    await cash_method(session, company, user)
    inv = await invoice(session, company, user)
    await voucher(session, company, user, [("1930", debit, 0), ("3001", 0, debit)], description=description)
    return await find_matching_vouchers_for_invoice(session, company, inv)

  async def test_does_not_read_invoice_number_f_1_inside_f_12(self, session: AsyncSession, company: UUID, user: User) -> None:
    [candidate] = await self.search_cash(session, company, user, "Betalning faktura F-12", 1000)
    assert candidate["confidence"] < 0.9
    assert "Fakturanummer" not in candidate["match_reason"]

  async def test_keeps_an_invoice_number_with_a_partial_amount_as_a_0_90_hint(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The TS queued a 400 debit, which the real amount band (989.98 to 1010.02 for a 1 000 invoice) never returns: 995
    # is inside the band and still does not settle the invoice.
    [candidate] = await self.search_cash(session, company, user, "Betalning faktura F-1", 995)
    assert candidate["confidence"] == 0.9
    assert "avviker" in candidate["match_reason"]

  async def test_gives_0_99_when_the_invoice_number_and_the_settling_amount_agree(self, session: AsyncSession, company: UUID, user: User) -> None:
    [candidate] = await self.search_cash(session, company, user, "Betalning faktura F-1", 1000)
    assert candidate["confidence"] == 0.99
    assert "beloppet stämmer" in candidate["match_reason"]


class TestPeriodLockedFlag:
  """fiscal_periods has no `status` column: open/locked/closed is derived from is_closed + locked_at."""

  async def single_accrual_candidate(self, session: AsyncSession, company: UUID, user: User) -> tuple[dict[str, Any], UUID]:
    inv = await invoice(session, company, user)
    period = await insert_period(session, company, user.id)
    await voucher(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)], description="Betalning faktura F-1", period=period)
    return inv, period

  async def test_reads_is_closed_and_locked_at_off_the_real_fiscal_periods_table(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The TS pinned the select string; against Postgres a phantom `status` column would raise and fail closed (locked).
    inv, _period = await self.single_accrual_candidate(session, company, user)
    [candidate] = await find_matching_vouchers_for_invoice(session, company, inv)
    assert candidate["period_locked"] is False

  @pytest.mark.parametrize(
    ("label", "is_closed", "locked", "expected"),
    [("open", False, False, False), ("locked", False, True, True), ("closed", True, True, True)],
  )
  async def test_flags_the_period_as_period_locked(
    self, session: AsyncSession, company: UUID, user: User, label: str, is_closed: bool, locked: bool, expected: bool
  ) -> None:
    inv, period = await self.single_accrual_candidate(session, company, user)
    await session.execute(
      text("""
        UPDATE fiscal_periods SET is_closed = :closed, closed_at = CASE WHEN :closed THEN now() END,
               locked_at = CASE WHEN :locked THEN TIMESTAMPTZ '2026-06-30 10:00:00+00' END
         WHERE id = :id
      """),
      {"closed": is_closed, "locked": locked, "id": period},
    )
    [candidate] = await find_matching_vouchers_for_invoice(session, company, inv)
    assert candidate["period_locked"] is expected, label

  async def test_fails_closed_a_fiscal_periods_lookup_error_does_not_advertise_the_period_as_open(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv, _period = await self.single_accrual_candidate(session, company, user)
    failing(session, monkeypatch, "FROM fiscal_periods WHERE id = ANY")
    [candidate] = await find_matching_vouchers_for_invoice(session, company, inv)
    assert candidate["period_locked"] is True


class Tail:
  """The link's tail as the TS mocked it: the suggestion clearing and document anchoring recorded, the bus spied."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.emitted: list[Any] = []
    self.cleared: list[tuple[Any, ...]] = []
    self.anchored: list[tuple[Any, ...]] = []
    self.released: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def emit(evt: Any, **_kwargs: Any) -> None:
      self.emitted.append(evt)

    async def clear(_session: AsyncSession, *args: Any) -> None:
      self.cleared.append(args)

    async def anchor(_session: AsyncSession, *args: Any) -> None:
      self.anchored.append(args)

    async def release(_session: AsyncSession, *args: Any, **kwargs: Any) -> None:
      self.released.append((args, kwargs))

    monkeypatch.setattr(event_bus, "emit", emit)
    monkeypatch.setattr(vm, "release_doubtful_reserve_after_change", release)
    monkeypatch.setattr(vm, "clear_settled_invoice_suggestions", clear)
    monkeypatch.setattr(vm, "anchor_customer_invoice_document", anchor)

  def of(self, event_type: str) -> list[Any]:
    return [e for e in self.emitted if e.type == event_type]

  def paid(self) -> list[Any]:
    return self.of("invoice.paid")


@pytest.fixture
def tail(monkeypatch: pytest.MonkeyPatch) -> Tail:
  return Tail(monkeypatch)


class TestLinkInvoiceToVoucher:
  """The wrapper's job is calling the RPC and mapping its jsonb result and transport errors; the guards themselves are
  covered by test_pg_voucher_matching.py against the real RPC."""

  async def linkable(self, session: AsyncSession, company: UUID, user: User, amount: float) -> tuple[dict[str, Any], UUID]:
    inv = await invoice(session, company, user)
    entry = await voucher(session, company, user, [("1930", amount, 0), ("1510", 0, amount)], entry_date=date(2026, 6, 1))
    return inv, entry

  async def link(self, session: AsyncSession, company: UUID, user: User, invoice_id: Any, entry: Any) -> vm.LinkOutcome:
    return await link_invoice_to_voucher(session, user.id, company, invoice_id=str(invoice_id), journal_entry_id=str(entry))

  async def test_passes_a_guard_rejection_from_the_rpc_through_unchanged(self, session: AsyncSession, company: UUID, user: User, tail: Tail) -> None:
    inv = await invoice(session, company, user, status="paid", paid_amount=1000, remaining_amount=0)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])
    outcome = await self.link(session, company, user, inv["id"], entry)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "LINK_VOUCHER_INVOICE_FULLY_PAID", {"status": "paid"})

  async def test_maps_an_rpc_transport_error_to_db_error(self, session: AsyncSession, company: UUID, user: User, tail: Tail) -> None:
    inv, entry = await self.linkable(session, company, user, 1000)
    async with refuse(session, "invoice_payments", "INSERT"):
      outcome = await self.link(session, company, user, inv["id"], entry)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "LINK_VOUCHER_DB_ERROR", {"reason": "connection reset"})

  async def test_retires_the_settled_invoice_suggestions_on_a_full_payment(self, session: AsyncSession, company: UUID, user: User, tail: Tail) -> None:
    inv, entry = await self.linkable(session, company, user, 1000)
    outcome = await self.link(session, company, user, inv["id"], entry)
    assert outcome.ok
    assert tail.cleared == [(company, "invoice", str(inv["id"]))]

  async def test_attaches_the_invoice_pdf_to_the_linked_verifikat_as_underlag_after_a_successful_link(
    self, session: AsyncSession, company: UUID, user: User, tail: Tail
  ) -> None:
    inv, entry = await self.linkable(session, company, user, 1000)
    outcome = await self.link(session, company, user, inv["id"], entry)
    assert outcome.ok
    assert tail.anchored == [(company, str(inv["id"]), str(user.id))]

  async def test_does_not_touch_the_invoice_pdf_when_the_rpc_rejects_the_link(self, session: AsyncSession, company: UUID, user: User, tail: Tail) -> None:
    inv = await invoice(session, company, user, status="paid", paid_amount=1000, remaining_amount=0)
    entry = await voucher(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])
    outcome = await self.link(session, company, user, inv["id"], entry)
    assert outcome.ok is False
    assert tail.anchored == []

  async def test_leaves_the_suggestions_alone_on_a_partial_payment(self, session: AsyncSession, company: UUID, user: User, tail: Tail) -> None:
    inv, entry = await self.linkable(session, company, user, 400)
    outcome = await self.link(session, company, user, inv["id"], entry)
    assert outcome.ok
    assert tail.cleared == []

  async def test_emits_invoice_paid_once_when_the_link_settles_the_invoice_in_full(self, session: AsyncSession, company: UUID, user: User, tail: Tail) -> None:
    inv, entry = await self.linkable(session, company, user, 1000)
    outcome = await self.link(session, company, user, inv["id"], entry)
    assert outcome.ok
    # A befarad kundförlust reserve the payment made unnecessary comes back, dated at the payment.
    assert tail.released == [((company, user.id, {"invoiceId": str(inv["id"]), "entryDate": "2026-06-01", "trigger": "payment"}), {})]
    [paid] = tail.paid()
    payload = paid.payload
    assert (str(payload.invoice["id"]), payload.invoice["status"]) == (str(inv["id"]), "paid")
    assert (payload.payment_amount, payload.payment_date, payload.user_id, payload.company_id) == (1000, "2026-06-01", str(user.id), str(company))

  async def test_announces_the_kursdifferens_verifikat_the_link_posts_with_journal_entry_committed(
    self, session: AsyncSession, company: UUID, user: User, tail: Tail
  ) -> None:
    # The one verifikat the link posts: a foreign invoice settled at another rate (3960/7960).
    await insert_accounts(session, company, user.id, "1510", "1930", "3960")
    inv = await invoice(session, company, user, currency="EUR", exchange_rate=11.375, subtotal=100, vat_amount=0, total=100, remaining_amount=100)
    entry = await voucher(session, company, user, [("1930", 1150, 0), ("1510", 0, 1150)], entry_date=date(2026, 6, 1), number=500)
    outcome = await self.link(session, company, user, inv["id"], entry)
    assert outcome.ok, outcome
    [committed] = tail.of("journal_entry.committed")
    posted = committed.payload.entry
    assert (posted["status"], posted["description"]) == ("posted", "Valutakursdifferens faktura F-1")
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in posted["lines"]] == [("1510", 12.5, 0), ("3960", 0, 12.5)]
    assert (committed.payload.user_id, committed.payload.company_id) == (str(user.id), str(company))

  async def test_announces_nothing_when_the_link_posts_no_kursdifferens(self, session: AsyncSession, company: UUID, user: User, tail: Tail) -> None:
    inv, entry = await self.linkable(session, company, user, 1000)
    outcome = await self.link(session, company, user, inv["id"], entry)
    assert outcome.ok
    assert tail.of("journal_entry.committed") == []

  async def test_does_not_emit_invoice_paid_when_the_link_only_pays_part_of_the_invoice(
    self, session: AsyncSession, company: UUID, user: User, tail: Tail
  ) -> None:
    inv, entry = await self.linkable(session, company, user, 400)
    outcome = await self.link(session, company, user, inv["id"], entry)
    assert outcome.ok
    assert tail.paid() == []
