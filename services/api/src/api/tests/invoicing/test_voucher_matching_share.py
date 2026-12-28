"""src/lib/invoices/__tests__/voucher-matching-share.test.ts (25, invoicing.delta.13): one verifikat that settles several
customer invoices (crm#1434), the stated share (`amount`) and the capacity rule, in the pre-stage validator, the link call
and the candidate search. The customer-side mirror of test_supplier_voucher_matching_share.py.

The reported case: a company migrated from another system booked one konstaterad kundförlust verifikat for several invoices
(Dr 635x, Dr 26xx / Cr 1510 for the sum). The link read the whole 1510 credit as the one invoice's settlement and refused
it, so the invoices stayed open in the kundreskontra although the ledger had cleared them.

The TS queued its answers; here the invoices, verifikat and payment rows are inserted, and every validator case is judged by
the RPC as well (LinkWorld.judge). All amounts are synthetic."""

import math
import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.invoices.voucher_label import VoucherNumber
from api.invoices.voucher_matching import ValidateResult, VoucherCandidate, find_matching_vouchers_for_invoice, link_invoice_to_voucher
from api.invoices.voucher_matching import validate_voucher_for_invoice_link as validate_link
from api.models.user import User
from api.tests.invoicing.conftest import upsert_settings
from api.tests.invoicing.test_voucher_matching_fx import Statements
from api.tests.invoicing.voucher_link_world import LinkWorld, VoucherLines, refusal, settlement
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def loss_lines(total: float) -> VoucherLines:
  """A konstaterad kundförlust for several invoices in one verifikat."""
  return [("6351", total * 0.8, 0), ("2611", total * 0.2, 0), ("1510", 0, total)]


def deposit_lines(total: float) -> VoucherLines:
  """Kontantmetoden: one deposit for several never-booked invoices."""
  return [("1930", total, 0), ("3001", 0, total * 0.8), ("2611", 0, total * 0.2)]


class World(LinkWorld):
  period: UUID

  async def verifikat(self, lines: VoucherLines, **columns: Any) -> UUID:
    values = {"entry_date": date(2026, 5, 3), "description": "Konstaterade kundförluster", "voucher_number": 17, **columns}
    entry, _ = await insert_entry(self.session, self.company, self.user.id, self.period, lines, **values)
    return entry

  async def validate(self, lines: VoucherLines, amount: float | None = None, *, used: tuple[float, ...] = (), used_currency: str = "SEK") -> ValidateResult:
    """A 1 500 kr invoice against a verifikat of `lines`, of which other invoices already use `used`."""
    entry = await self.verifikat(lines)
    await self.used_by_others(entry, used, used_currency)
    return await self.judge(await self.invoice(1500), entry, amount)


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User) -> World:
  world = World(session, company, user)
  world.period = await insert_period(session, company, user.id)
  return world


class TestValidateAVerifikatThatSettlesSeveralInvoices:
  async def test_the_report_without_a_stated_share_the_whole_credit_is_still_refused(self, w: World) -> None:
    result = await w.validate(loss_lines(6000))
    assert refusal(result) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"ar_credit": 6000, "remaining": 1500})

  async def test_the_stated_share_settles_the_invoice_and_leaves_the_rest_for_the_others(self, w: World) -> None:
    assert settlement(await w.validate(loss_lines(6000), 1500)) == (True, 1500, 0, True, 4500)

  async def test_a_share_smaller_than_the_invoice_is_a_part_settlement(self, w: World) -> None:
    assert settlement(await w.validate(loss_lines(6000), 400)) == (True, 400, 1100, False, 5600)

  async def test_refuses_a_share_larger_than_the_invoice_has_left(self, w: World) -> None:
    result = await w.validate(loss_lines(6000), 1500.01)
    assert refusal(result) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"amount": 1500.01, "remaining": 1500})

  async def test_refuses_a_share_larger_than_the_verifikat_has_left_after_its_other_invoices(self, w: World) -> None:
    result = await w.validate(loss_lines(6000), 1500, used=(5000,))
    details = {"amount": 1500, "available": 1000, "ar_credit": 6000, "already_linked": 5000}
    assert refusal(result) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", details)

  @pytest.mark.parametrize("amount", [None, 500])
  async def test_a_verifikat_used_up_by_other_invoices_has_nothing_left_with_or_without_a_share(self, w: World, amount: float | None) -> None:
    result = await w.validate(loss_lines(6000), amount, used=(4500, 1500))
    assert refusal(result) == (False, "LINK_VOUCHER_FULLY_ALLOCATED", {"ar_credit": 6000, "already_linked": 6000})

  async def test_the_last_invoice_takes_what_is_left_without_a_share_when_it_fits(self, w: World) -> None:
    result = await w.validate(loss_lines(6000), used=(4500,))
    assert (settlement(result), result.ar_credit_amount) == ((True, 1500, 0, True, 0), 1500)

  async def test_a_second_invoice_can_no_longer_take_the_same_credit_in_full(self, w: World) -> None:
    result = await w.validate(loss_lines(1500), used=(1500,))
    assert refusal(result) == (False, "LINK_VOUCHER_FULLY_ALLOCATED", {"ar_credit": 1500, "already_linked": 1500})

  async def test_the_own_row_of_this_invoice_is_the_already_linked_guards_not_capacity(self, w: World) -> None:
    entry, invoice = await w.verifikat(loss_lines(6000)), await w.invoice(1500)
    await w.payment_row(invoice["id"], entry, 1000)
    assert refusal(await w.judge(invoice, entry, 500)) == (False, "LINK_VOUCHER_ALREADY_LINKED", None)

  async def test_rows_in_another_currency_leave_no_readable_capacity(self, w: World) -> None:
    result = await w.validate(loss_lines(6000), 1500, used=(100,), used_currency="EUR")
    assert refusal(result) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": "SEK", "reason": "voucher_settles_other_currency"})

  @pytest.mark.parametrize("amount", [0, -1500, 0.004, math.nan])
  async def test_a_share_that_is_no_amount_is_refused_before_any_read(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch, amount: float
  ) -> None:
    async def no_reads(*_args: Any, **_kwargs: Any) -> Any:
      raise AssertionError("nothing may be read")

    monkeypatch.setattr(session, "execute", no_reads)
    invoice = {"id": str(uuid4()), "currency": "SEK", "total": 1500, "paid_amount": 0, "remaining_amount": 1500}
    result = await validate_link(session, company, invoice, str(uuid4()), amount)
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_AMOUNT_INVALID")
    assert result.details is not None and result.details["amount"] is amount

  @pytest.mark.parametrize("amount", [0, -1500, 0.004, math.nan])
  async def test_the_rpc_refuses_a_share_that_is_no_amount(self, w: World, amount: float) -> None:
    # Port-only.
    outcome = await link_invoice_to_voucher(w.session, w.user.id, w.company, invoice_id=str(uuid4()), journal_entry_id=str(uuid4()), amount=amount)
    assert (outcome.ok, outcome.code) == (False, "LINK_VOUCHER_AMOUNT_INVALID")

  async def test_reads_the_share_to_the_ore(self, w: World) -> None:
    result = await w.validate(loss_lines(6000), 1499.996)
    assert (result.ok, result.payment_amount) == (True, 1500)


class TestAShareOfA19xxDebitOnKontantmetoden:
  async def test_names_the_19xx_side_when_the_share_is_more_than_the_deposit_has_left(self, w: World) -> None:
    await upsert_settings(w.session, w.company, w.user.id, accounting_method="cash")
    result = await w.validate(deposit_lines(2000), 1500, used=(1000,))
    details = {"amount": 1500, "available": 1000, "bank_debit": 2000, "already_linked": 1000}
    assert refusal(result) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", details)


class TestAShareAndAForeignInvoice:
  async def test_a_kronor_verifikat_takes_no_share_of_a_foreign_invoice(self, w: World) -> None:
    # The kursdifferens would be a guess.
    invoice = await w.invoice(100, currency="EUR", exchange_rate=Decimal(11))
    result = await w.judge(invoice, await w.verifikat(loss_lines(5000)), 100)
    details = {"invoice_currency": "EUR", "line_currency": "SEK", "reason": "amount_needs_invoice_currency"}
    assert refusal(result) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH", details)

  async def test_a_kronor_verifikat_another_invoice_uses_settles_no_foreign_one(self, w: World) -> None:
    # Port-only: the SEK-booked fallback reads the verifikat as this invoice's whole remainder.
    entry = await w.verifikat(loss_lines(1100))
    await w.used_by_others(entry, (100,))
    invoice = await w.invoice(100, currency="EUR", exchange_rate=Decimal(11))
    assert refusal(await w.judge(invoice, entry)) == (False, "LINK_VOUCHER_FULLY_ALLOCATED", {"linked_rows": 1})


class TestTheShareReachesTheRpcOnlyWhenStated:
  @pytest.fixture
  def sent(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    real = posting_port.commit_sql_posting

    async def spy(session: AsyncSession, company_id: Any, user_id: Any, *, fn: str, args: list[Any]) -> Any:
      calls.append((fn, args))
      return await real(session, company_id, user_id, fn=fn, args=args)

    monkeypatch.setattr(posting_port, "commit_sql_posting", spy)
    return calls

  async def test_a_stated_share_is_sent_and_the_rest_of_the_verifikat_comes_back(self, w: World, sent: list[Any]) -> None:
    invoice, entry = str((await w.invoice(1500))["id"]), str(await w.verifikat(loss_lines(6000)))
    outcome = await link_invoice_to_voucher(w.session, w.user.id, w.company, invoice_id=invoice, journal_entry_id=entry, amount=1500)
    assert outcome.ok and outcome.result is not None, outcome
    assert (outcome.result["voucherRemaining"], outcome.result["paymentAmount"], outcome.result["invoiceStatus"]) == (4500, 1500, "paid")
    assert sent == [("link_invoice_to_voucher", [{"invoice_id": invoice, "journal_entry_id": entry, "notes": None, "amount": 1500}])]

  async def test_without_a_share_none_is_sent(self, w: World, sent: list[Any]) -> None:
    # The TS answered null for a database older than voucher_remaining; the port always answers what is left.
    invoice, entry = str((await w.invoice(1500))["id"]), str(await w.verifikat(loss_lines(1500)))
    outcome = await link_invoice_to_voucher(w.session, w.user.id, w.company, invoice_id=invoice, journal_entry_id=entry)
    assert outcome.ok and outcome.result is not None, outcome
    assert outcome.result["voucherRemaining"] == 0
    assert sent == [("link_invoice_to_voucher", [{"invoice_id": invoice, "journal_entry_id": entry, "notes": None, "amount": None}])]

  async def test_the_link_stands_when_the_bank_row_reconcile_fails_in_the_database(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(inner: AsyncSession, *_args: Any, **_kwargs: Any) -> None:
      await inner.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr("api.invoices.voucher_matching.auto_reconcile_transaction_for_linked_voucher", failing)
    invoice, entry = str((await w.invoice(1500))["id"]), str(await w.verifikat(loss_lines(1500)))
    outcome = await link_invoice_to_voucher(w.session, w.user.id, w.company, invoice_id=invoice, journal_entry_id=entry)
    assert outcome.ok and outcome.result is not None and outcome.result["reconciledTransactionId"] is None
    # Port only: PostgREST committed the link before the reconcile ran, here both share the transaction.
    assert (await w.session.execute(text("SELECT 1"))).scalar_one() == 1


class TestFindAVerifikatThatSettlesSeveralInvoices:
  async def find(self, w: World, **options: Any) -> list[VoucherCandidate]:
    invoice = await w.invoice(2000, invoice_number="4711")
    return await find_matching_vouchers_for_invoice(w.session, w.company, invoice, **options)

  async def test_is_offered_where_a_person_picks_as_a_weak_match_carrying_the_share_to_propose(self, w: World) -> None:
    entry = await w.verifikat(loss_lines(8000))
    [candidate] = await self.find(w, include_shared=True)
    assert (candidate["journal_entry_id"], candidate["ar_credit_amount"], candidate["link_amount"]) == (str(entry), 8000, 2000)
    assert "already_linked" not in candidate and "whole_remainder" not in candidate
    assert candidate["confidence"] < 0.7

  async def test_is_not_offered_without_include_shared(self, w: World) -> None:
    # Nothing but the amount would tie it to the invoice.
    await w.verifikat(loss_lines(8000))
    assert await self.find(w) == []

  async def test_offers_what_is_left_after_the_invoices_already_linked_and_says_how_much_they_use(self, w: World) -> None:
    await w.used_by_others(await w.verifikat(loss_lines(8000)), (3000, 2000, 1000))
    [candidate] = await self.find(w, include_shared=True)
    assert (candidate["ar_credit_amount"], candidate["already_linked"]) == (2000, 6000)
    assert "link_amount" not in candidate
    assert candidate["match_reason"].startswith("Exakt belopp")

  async def test_is_no_candidate_when_other_invoices_use_all_of_it(self, w: World) -> None:
    await w.used_by_others(await w.verifikat(loss_lines(8000)), (6000, 2000))
    assert await self.find(w, include_shared=True) == []

  async def test_is_no_candidate_when_it_is_already_linked_to_this_invoice(self, w: World) -> None:
    entry, invoice = await w.verifikat(loss_lines(8000)), await w.invoice(2000, invoice_number="4711")
    await w.payment_row(invoice["id"], entry, 500)
    assert await find_matching_vouchers_for_invoice(w.session, w.company, invoice, include_shared=True) == []

  async def test_is_no_candidate_when_a_row_on_it_is_in_another_currency(self, w: World) -> None:
    # The used part is unreadable.
    await w.used_by_others(await w.verifikat(loss_lines(8000)), (100,), "EUR")
    assert await self.find(w, include_shared=True) == []

  async def test_reads_every_payment_row_on_the_candidates_whichever_invoice_it_belongs_to(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = await w.verifikat(loss_lines(8000))
    statements = Statements(w.session, monkeypatch)
    await self.find(w, include_shared=True)
    [(sql, params)] = [(s, p) for s, p in statements.sent if "FROM invoice_payments" in s]
    assert params == {"c": str(w.company), "ids": [str(entry)]}
    assert "invoice_id" not in sql.split("WHERE")[1]

  async def test_a_verifikat_named_by_its_number_is_read_at_any_date_and_offered_although_its_amount_ties_it_to_nothing(self, w: World) -> None:
    # Booked half a year after the due date, outside the suggestions' window, and with less left than the invoice needs.
    entry = await w.verifikat(loss_lines(900), entry_date=date(2026, 12, 31))
    await w.verifikat(loss_lines(900), entry_date=date(2026, 12, 31), voucher_series="B")
    await w.verifikat(loss_lines(900), entry_date=date(2026, 12, 31), voucher_number=18)
    invoice = await w.invoice(2000, invoice_number="4711")
    assert await find_matching_vouchers_for_invoice(w.session, w.company, invoice, include_shared=True) == []
    [candidate] = await find_matching_vouchers_for_invoice(w.session, w.company, invoice, include_shared=True, voucher=VoucherNumber("A", 17))
    assert (candidate["journal_entry_id"], candidate["ar_credit_amount"]) == (str(entry), 900)
    assert "link_amount" not in candidate
    assert candidate["confidence"] < 0.7
    assert re.match("Sökt på verifikationsnumret", candidate["match_reason"])

  async def test_a_number_without_a_series_matches_it_in_every_series(self, w: World) -> None:
    named = {str(await w.verifikat(loss_lines(8000), voucher_series=series)) for series in ("A", "B")}
    await w.verifikat(loss_lines(8000), voucher_number=18)
    found = await self.find(w, include_shared=True, voucher=VoucherNumber(None, 17))
    assert {c["journal_entry_id"] for c in found} == named
