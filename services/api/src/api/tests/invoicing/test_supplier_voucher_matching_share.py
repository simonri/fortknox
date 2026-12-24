"""src/lib/invoices/__tests__/supplier-voucher-matching-share.test.ts (invoicing.delta.12): one verifikat that pays several
debts (GitHub issue 3490), the stated share (`amount`) and the capacity rule, in the pre-stage validator, the link call and
the candidate matcher.

The reported case: a company came in by SIE, so an old supplier debt is only part of the 2440 opening balance. One bank
payment paid that debt and a new invoice, booked as one verifikat (Dr 2440 for the sum / Cr 1930). The link read the whole
debit as the new invoice's payment and refused it.

The RPC is the authority; what is pinned here is that this half gives the same answers before anything is staged, and that
the matcher offers such a voucher only where a person picks. The queued answers of the TS are rows here (the harness of
test_supplier_voucher_matching); the vouchers are manual ones, as the bank_transaction rows of the TS need a booked bank row in
the database (BANK_BOOKING_CONTEXT_REQUIRED)."""

import math
import re
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.supplier_voucher_matching import (
  SupplierVoucherCandidate,
  ValidateSupplierVoucherResult,
  find_matching_vouchers_for_supplier_invoice,
  link_supplier_invoice_to_voucher,
  validate_voucher_for_supplier_invoice_link,
)
from api.invoices.voucher_label import VoucherNumber
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.invoicing.test_supplier_voucher_matching import AP_DEBIT, BANK_CREDIT, Rpc, Side, payment_row, rpc, supplier_invoice
from api.tests.invoicing.test_voucher_matching_fx import FxLine, fx_entry
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Lines = list[tuple[str, Any, Any]]


def payable_lines(total: float) -> Lines:
  """Faktureringsmetoden: one debit on 2440 for everything the payment covered."""
  return [("2440", total, 0), ("1930", 0, total)]


def cash_lines(total: float) -> Lines:
  """Kontantmetoden: the cost against the bank account, no 244x line."""
  return [("4010", total, 0), ("1930", 0, total)]


@pytest.fixture
def side(monkeypatch: pytest.MonkeyPatch) -> Side:
  fake = Side(AP_DEBIT)
  monkeypatch.setattr(supplier_invoices_service, "supplier_invoice_settlement_side", fake)
  return fake


async def validate(
  session: AsyncSession, company: UUID, user: User, lines: Lines, amount: float | None = None, *, rows: Sequence[tuple[str, float, str]] = ()
) -> ValidateSupplierVoucherResult:
  """A 1 250 kr invoice against a verifikat of `lines`; `rows` are payment rows already on it: (whose, amount, currency)."""
  period = await insert_period(session, company, user.id)
  own = await insert_supplier_invoice(session, company, user.id, total=1250, paid_amount=0, remaining_amount=1250)
  entry, _ = await insert_entry(session, company, user.id, period, lines, entry_date=date(2026, 4, 28))
  for whose, paid, currency in rows:
    invoice = own if whose == "own" else await insert_supplier_invoice(session, company, user.id, total=paid, remaining_amount=0)
    await payment_row(session, company, user, invoice, entry, paid, currency)
  # The invoice as the caller read it: 1 250 kr owed.
  row = {"id": str(own), "currency": "SEK", "exchange_rate": None, "total": 1250, "paid_amount": 0, "remaining_amount": 1250, "due_date": "2026-05-01"}
  return await validate_voucher_for_supplier_invoice_link(session, company, row, str(entry), amount)


def refusal(result: ValidateSupplierVoucherResult) -> tuple[bool, str | None, dict[str, Any] | None]:
  return result.ok, result.code, result.details


@pytest.mark.usefixtures("side")
class TestValidateAVerifikatThatPaysSeveralDebts:
  async def test_the_report_without_a_stated_share_the_whole_debit_is_still_refused_nothing_is_split_on_a_guess(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # 5 250 kr left the bank: 4 000 kr for a debt that is only in the 2440 opening balance, 1 250 kr for this invoice.
    result = await validate(session, company, user, payable_lines(5250))
    assert refusal(result) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"ap_debit": 5250, "remaining": 1250})

  async def test_the_stated_share_settles_the_invoice_and_leaves_the_rest_of_the_verifikat(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate(session, company, user, payable_lines(5250), 1250)
    assert result.ok
    assert (result.settlement_side, result.payment_amount, result.is_fully_paid, result.remaining_after) == ("ap_debit", 1250, True, 0)
    # What the old debt took: it has no invoice here, so nothing links it.
    assert result.voucher_remaining_after == 4000

  async def test_a_share_smaller_than_the_invoice_is_a_part_payment(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate(session, company, user, payable_lines(5250), 400)
    assert result.ok
    assert (result.payment_amount, result.is_fully_paid, result.remaining_after, result.voucher_remaining_after) == (400, False, 850, 4850)

  async def test_refuses_a_share_larger_than_the_invoice_has_left(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate(session, company, user, payable_lines(5250), 1300)
    assert refusal(result) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"amount": 1300, "remaining": 1250})

  async def test_refuses_a_share_larger_than_the_verifikat_has_left_after_other_invoices(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate(session, company, user, payable_lines(5250), 1250, rows=[("other", 4500, "SEK")])
    details = {"amount": 1250, "available": 750, "ap_debit": 5250, "already_linked": 4500}
    assert refusal(result) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", details)

  async def test_a_244x_verifikat_another_invoice_has_used_in_full_is_refused(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate(session, company, user, payable_lines(1250), rows=[("other", 1250, "SEK")])
    assert refusal(result) == (False, "LINK_SI_VOUCHER_FULLY_ALLOCATED", {"ap_debit": 1250, "already_linked": 1250})

  async def test_what_the_verifikat_has_left_links_without_a_stated_share_when_it_fits_inside_the_invoice(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    result = await validate(session, company, user, payable_lines(5250), rows=[("other", 4000, "SEK")])
    assert (result.ok, result.ap_debit_amount, result.payment_amount, result.voucher_remaining_after) == (True, 1250, 1250, 0)

  async def test_the_own_row_of_this_invoice_does_not_count_against_the_capacity(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The repeated link keeps its answer.
    result = await validate(session, company, user, payable_lines(1250), rows=[("own", 1250, "SEK")])
    assert refusal(result) == (False, "LINK_SI_VOUCHER_ALREADY_LINKED", None)

  async def test_refuses_rows_in_another_currency_on_the_verifikat_the_used_part_cannot_be_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate(session, company, user, payable_lines(5250), 1250, rows=[("other", 100, "EUR")])
    assert refusal(result) == (
      False,
      "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
      {"invoice_currency": "SEK", "reason": "voucher_settles_other_currency"},
    )

  @pytest.mark.parametrize("amount", [0, -1250, 0.004, math.nan, math.inf])
  async def test_refuses_a_share_that_is_no_amount_before_reading_anything(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch, amount: float
  ) -> None:
    async def no_reads(*_args: Any, **_kwargs: Any) -> Any:
      raise AssertionError("nothing may be read")

    monkeypatch.setattr(session, "execute", no_reads)
    invoice = {"id": str(uuid4()), "currency": "SEK", "total": 1250, "paid_amount": 0, "remaining_amount": 1250}
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(uuid4()), amount)
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_AMOUNT_INVALID")

  async def test_reads_the_share_to_the_ore(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate(session, company, user, payable_lines(5250), 1250.004)
    assert (result.ok, result.payment_amount) == (True, 1250)


@pytest.mark.usefixtures("side")
class TestAShareAndAForeignInvoice:
  async def eur_invoice(self, session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
    return await supplier_invoice(
      session, company, user, total=100, paid_amount=0, remaining_amount=100, currency="EUR", exchange_rate=Decimal("11"), due_date=date(2026, 6, 30)
    )

  async def test_a_verifikat_whose_244x_debit_is_in_the_invoice_currency_takes_a_share(self, session: AsyncSession, company: UUID, user: User) -> None:
    # 300 EUR left the books on one verifikat; this invoice is 100 EUR of it.
    lines: list[FxLine] = [("2440", 3300, 0, "EUR", 300), ("1930", 0, 3300, "SEK", None)]
    entry = str(await fx_entry(session, company, user, lines))
    invoice = await self.eur_invoice(session, company, user)
    without = await validate_voucher_for_supplier_invoice_link(session, company, invoice, entry)
    assert refusal(without) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"ap_debit": 300, "remaining": 100})

    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, entry, 100)
    assert (result.ok, result.payment_amount, result.voucher_remaining_after) == (True, 100, 200)

  async def test_a_kronor_verifikat_takes_no_share_the_kursdifferens_of_a_part_would_be_a_guess(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, [("2440", 5250, 0, "SEK", None), ("1930", 0, 5250, "SEK", None)])
    result = await validate_voucher_for_supplier_invoice_link(session, company, await self.eur_invoice(session, company, user), str(entry), 100)
    details = {"invoice_currency": "EUR", "line_currency": "SEK", "reason": "amount_needs_invoice_currency"}
    assert refusal(result) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH", details)

  async def test_a_kronor_verifikat_that_settles_the_whole_foreign_invoice_still_does_without_a_share(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    entry = await fx_entry(session, company, user, [("2440", 1130, 0, "SEK", None), ("1930", 0, 1130, "SEK", None)])
    result = await validate_voucher_for_supplier_invoice_link(session, company, await self.eur_invoice(session, company, user), str(entry))
    assert (result.ok, result.payment_amount, result.voucher_remaining_after) == (True, 100, 0)

  async def test_a_kronor_verifikat_worth_more_than_the_invoice_is_not_offered_as_a_shared_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Port-only: shareable is false on the SEK-booked fallback. 1 160 kr is 105.45 EUR at 11, within the 10 % of the gate.
    await fx_entry(session, company, user, [("2440", 1160, 0, "SEK", None), ("1930", 0, 1160, "SEK", None)])
    invoice = await self.eur_invoice(session, company, user)
    assert await find_matching_vouchers_for_supplier_invoice(session, company, invoice, include_shared=True) == []


class TestAShareOfA19xxCreditOnKontantmetoden:
  @pytest.fixture(autouse=True)
  def bank_side(self, side: Side) -> None:
    side.answer = BANK_CREDIT

  async def test_one_payout_that_paid_two_purchases_settles_this_invoice_with_its_share(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate(session, company, user, cash_lines(5250), 1250)
    assert (result.ok, result.settlement_side, result.payment_amount, result.voucher_remaining_after) == (True, "bank_credit", 1250, 4000)

  async def test_names_the_19xx_side_when_the_share_is_more_than_the_payout_has_left(self, session: AsyncSession, company: UUID, user: User) -> None:
    result = await validate(session, company, user, cash_lines(5250), 1250, rows=[("other", 4500, "SEK")])
    details = {"amount": 1250, "available": 750, "bank_credit": 5250, "already_linked": 4500}
    assert refusal(result) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", details)

  async def test_a_payout_named_by_its_number_is_read_outside_the_amount_band(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Port-only: the 19xx band is for the search nobody named a voucher in.
    period = await insert_period(session, company, user.id)
    invoice = await supplier_invoice(session, company, user, total=1250, remaining_amount=1250, paid_amount=0, due_date=date(2026, 5, 1))
    entry, _ = await insert_entry(session, company, user.id, period, cash_lines(5250), entry_date=date(2026, 4, 28), voucher_number=12)
    assert await find_matching_vouchers_for_supplier_invoice(session, company, invoice, include_shared=True) == []
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice, include_shared=True, voucher=VoucherNumber("A", 12))
    assert (candidate["journal_entry_id"], candidate["link_amount"]) == (str(entry), 1250)


class TestTheStatedShareReachesTheRpc:
  OK = {
    "ok": True,
    "payment_id": "sip-1",
    "invoice_status": "paid",
    "paid_amount": 1250,
    "remaining_amount": 0,
    "payment_amount": 1250,
    "journal_entry_id": "je-1",
    "currency": "SEK",
  }

  async def test_sends_the_amount_and_answers_with_what_the_verifikat_has_left(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake = Rpc({**self.OK, "voucher_remaining": 4000})
    rpc(monkeypatch, fake)
    invoice = str(uuid4())
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice, journal_entry_id="je-1", amount=1250)
    assert fake.calls == [(company, user.id, {"supplier_invoice_id": invoice, "journal_entry_id": "je-1", "notes": None, "amount": 1250})]
    assert outcome.ok and outcome.result is not None
    assert (outcome.result["paymentAmount"], outcome.result["voucherRemaining"]) == (1250, 4000)

  async def test_without_a_share_none_is_sent_and_an_answer_without_a_remainder_is_none(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake = Rpc(self.OK)
    rpc(monkeypatch, fake)
    invoice = str(uuid4())
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice, journal_entry_id="je-1")
    assert fake.calls == [(company, user.id, {"supplier_invoice_id": invoice, "journal_entry_id": "je-1", "notes": None, "amount": None})]
    assert outcome.ok and outcome.result is not None and outcome.result["voucherRemaining"] is None

  async def test_passes_the_refusal_of_a_share_through_with_its_details(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    details = {"amount": 1250, "available": 750, "ap_debit": 5250, "already_linked": 4500}
    rpc(monkeypatch, Rpc({"ok": False, "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", "details": details}))
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(uuid4()), journal_entry_id="je-1", amount=1250)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", details)

  async def test_records_the_kursdifferens_event_only_for_a_foreign_invoice_settled_without_a_share(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Port-only: voucherLinkEvents through the posting port.
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    fake = Rpc({"ok": False, "code": "LINK_SI_VOUCHER_NOT_POSTED"})
    rpc(monkeypatch, fake)
    entry = str(await fx_entry(session, company, user, [("2440", 1130, 0, "SEK", None), ("1930", 0, 1130, "SEK", None)]))
    kronor = str(await insert_supplier_invoice(session, company, user.id, total=1130, remaining_amount=1130))
    euro = str(await insert_supplier_invoice(session, company, user.id, total=100, remaining_amount=80, currency="EUR", exchange_rate=Decimal("11")))
    for invoice, amount in ((kronor, None), (euro, 50), (euro, None)):
      await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice, journal_entry_id=entry, amount=amount)
    sent = [input_.get("business_events") for _, _, input_ in fake.calls]
    assert sent[:2] == [None, None]
    assert sent[2] is not None and sent[2]["mode"] == "strict"
    sql = "SELECT id::text AS id, occurred_on::text AS day, currency, amount FROM business_events WHERE company_id = :c"
    rows = (await session.execute(text(sql), {"c": company})).mappings().all()
    assert [dict(r) for r in rows] == [{"id": sent[2]["ids"][0], "day": "2026-06-28", "currency": "EUR", "amount": 80}]


@pytest.mark.usefixtures("side")
class TestFindAVerifikatWithMoreLeftThanTheInvoiceNeeds:
  async def world(self, session: AsyncSession, company: UUID, user: User) -> tuple[UUID, dict[str, Any]]:
    period = await insert_period(session, company, user.id)
    invoice = await supplier_invoice(
      session,
      company,
      user,
      total=1250,
      paid_amount=0,
      remaining_amount=1250,
      due_date=date(2026, 5, 1),
      supplier_invoice_number="LF-77001",
      arrival_number=999999,
    )
    return period, invoice

  async def entry(self, session: AsyncSession, company: UUID, user: User, period: UUID, debit: float, **columns: Any) -> str:
    values = {"entry_date": date(2026, 4, 28), "description": "LB-utbetalning", "voucher_number": 12, **columns}
    entry, _ = await insert_entry(session, company, user.id, period, payable_lines(debit), **values)
    return str(entry)

  async def used_by_another(self, session: AsyncSession, company: UUID, user: User, entry: str, amount: float) -> None:
    other = await insert_supplier_invoice(session, company, user.id, total=amount, remaining_amount=0)
    await payment_row(session, company, user, other, UUID(entry), amount)

  async def test_is_not_offered_where_nobody_picks_the_unattended_pass_keeps_to_amount_matches(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    await self.entry(session, company, user, period, 5250)
    assert await find_matching_vouchers_for_supplier_invoice(session, company, invoice) == []

  async def test_is_offered_where_a_person_picks_as_a_weak_match_carrying_the_share_to_state(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    entry = await self.entry(session, company, user, period, 5250)
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice, include_shared=True)
    assert (candidate["journal_entry_id"], candidate["ap_debit_amount"], candidate["settlement_side"], candidate["link_amount"]) == (
      entry,
      5250,
      "ap_debit",
      1250,
    )
    # Far under the unattended auto-link bar (0.95) and a "weak match" (< 0.7) to the picker. Port-only, the exact figure:
    # 0.4 + 0.09 * (1 - 3/90), rounded to 0.487, plus the 7-day bump.
    assert candidate["confidence"] == pytest.approx(0.537)
    assert re.match(r"Verifikationen har 5.250,00 SEK kvar, mer än fakturans belopp", candidate["match_reason"])

  async def test_offers_what_is_left_after_another_invoice_took_part_of_it_and_says_how_much(self, session: AsyncSession, company: UUID, user: User) -> None:
    # crm#1434.
    period, invoice = await self.world(session, company, user)
    await self.used_by_another(session, company, user, await self.entry(session, company, user, period, 5250), 4000)
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice, include_shared=True)
    assert (candidate["ap_debit_amount"], candidate["already_linked"]) == (1250, 4000)
    assert "link_amount" not in candidate

  async def test_a_verifikat_named_by_its_number_is_read_at_any_date(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    late = await self.entry(session, company, user, period, 5250, entry_date=date(2026, 12, 15))
    await self.entry(session, company, user, period, 1250, voucher_number=13)
    find = find_matching_vouchers_for_supplier_invoice
    [candidate] = await find(session, company, invoice, include_shared=True, voucher=VoucherNumber(series="A", number=12))
    assert (candidate["journal_entry_id"], candidate["link_amount"]) == (late, 1250)
    # Port-only: any series without one, none in another, and a part payment offered because it was asked for by name.
    assert [c["journal_entry_id"] for c in await find(session, company, invoice, include_shared=True, voucher=VoucherNumber(None, 12))] == [late]
    assert await find(session, company, invoice, include_shared=True, voucher=VoucherNumber("B", 12)) == []
    part = await self.entry(session, company, user, period, 300, voucher_number=14, entry_date=date(2026, 12, 16))
    [named] = await find(session, company, invoice, voucher=VoucherNumber("A", 14))
    assert (named["journal_entry_id"], named["confidence"]) == (part, 0.5)
    assert named["match_reason"].startswith("Sökt på verifikationsnumret")

  async def test_ranks_under_a_verifikat_whose_amount_is_the_amount_of_the_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    shared = await self.entry(session, company, user, period, 5250)
    exact = await self.entry(session, company, user, period, 1250, description="Betalning", voucher_number=13)
    result = await find_matching_vouchers_for_supplier_invoice(session, company, invoice, include_shared=True)
    assert [c["journal_entry_id"] for c in result] == [exact, shared]
    assert [c.get("link_amount") for c in result] == [None, 1250]

  async def test_puts_the_payment_run_closest_to_the_due_date_first_not_the_oldest_one_in_the_window(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Weekly payment runs, each larger than the invoice: the one that paid an invoice due 2026-05-01 is far more likely the
    # run of 05-04 than the run of 02-16.
    period, invoice = await self.world(session, company, user)
    runs = [(date(2026, 2, 16), 9000), (date(2026, 4, 13), 7000), (date(2026, 5, 4), 5250), (date(2026, 7, 20), 8000)]
    feb, apr, may, jul = [await self.entry(session, company, user, period, debit, entry_date=day, voucher_number=20 + i) for i, (day, debit) in enumerate(runs)]
    result: list[SupplierVoucherCandidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice, include_shared=True)
    assert [c["journal_entry_id"] for c in result] == [may, apr, feb, jul]
    # Every one of them stays a weak match.
    assert max(c["confidence"] for c in result) < 0.7
    assert min(c["confidence"] for c in result) >= 0.4

  async def test_scores_a_244x_verifikat_on_what_other_invoices_have_left_of_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    # 4 000 kr of the 5 250 kr are another invoice's: what is left is exactly this invoice, so it needs no stated share.
    period, invoice = await self.world(session, company, user)
    await self.used_by_another(session, company, user, await self.entry(session, company, user, period, 5250), 4000)
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)
    assert candidate["ap_debit_amount"] == 1250
    assert "link_amount" not in candidate
    assert candidate["confidence"] >= 0.8

  async def test_drops_a_244x_verifikat_other_invoices_have_used_in_full_and_one_already_linked_to_this_invoice(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period, invoice = await self.world(session, company, user)
    await self.used_by_another(session, company, user, await self.entry(session, company, user, period, 1250), 1250)
    linked = await self.entry(session, company, user, period, 5250, voucher_number=13)
    await payment_row(session, company, user, UUID(invoice["id"]), UUID(linked), 400)
    assert await find_matching_vouchers_for_supplier_invoice(session, company, invoice, include_shared=True) == []

  async def test_the_service_door_passes_the_picker_options_on(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Port-only: api.invoices.service's options {includeShared, voucher}.
    from api.invoices import service as invoices

    period, invoice = await self.world(session, company, user)
    late = await self.entry(session, company, user, period, 5250, entry_date=date(2026, 12, 15))
    options = {"includeShared": True, "voucher": VoucherNumber(series="A", number=12)}
    assert [c["journal_entry_id"] for c in await invoices.find_matching_vouchers_for_supplier_invoice(session, company, invoice, options)] == [late]
    assert await invoices.find_matching_vouchers_for_supplier_invoice(session, company, invoice) == []


@pytest.mark.usefixtures("side")
class TestTheRegistrationFirstStub:
  async def test_only_a_deferring_companys_unbooked_invoice_waits_for_the_port(self, session: AsyncSession, company: UUID, user: User) -> None:
    """Port-only: supplier_invoices/registration_first.py answers "not required" everywhere else, so a link is refused by
    nothing it was not refused by before."""
    from api.common.port_stub import PortStub

    invoice = str(await insert_supplier_invoice(session, company, user.id, total=1250, remaining_amount=1250))
    link = {"supplier_invoice_id": invoice, "journal_entry_id": str(uuid4())}
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, **link)
    assert (outcome.ok, outcome.code) == (False, "LINK_SI_VOUCHER_VOUCHER_NOT_FOUND")
    await session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, accounting_method, defer_invoice_booking) VALUES (:u, :c, 'accrual', true)
        ON CONFLICT (company_id) DO UPDATE SET accounting_method = 'accrual', defer_invoice_booking = true
      """),
      {"u": user.id, "c": company},
    )
    with pytest.raises(PortStub):
      await link_supplier_invoice_to_voucher(session, user.id, company, **link)
