"""Port of tests/pg/link-supplier-invoice-voucher-share.pg.test.ts (migration
20261011153000_link_supplier_invoice_to_voucher_share, GitHub issue 3490), against
api.supplier_invoices.voucher_settlement_rpc.link_supplier_invoice_to_voucher.

One bank payment often pays several leverantörsskulder and is booked as one verifikat. `amount` states the share that
pays this invoice. The payment rows pointing at one verifikat never add up to more than its settlement side, nothing is
split on a guess, and a share is refused where the verifikat is not in the invoice's currency.

'two invoices reaching for the last of one verifikat at the same moment' needs two transactions that really commit, so it
runs on a scratch database of this module's own. 'exists once, ... the grants restated' becomes "no SQL function of that
name is left, and the share is the sixth argument, defaulted" (no roles or grants under PLAN 4.1 step 4).
"""

import asyncio
import inspect
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.supplier_invoices.service import link_supplier_invoice_to_voucher
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, post, scalar
from api.tests.fixtures.scratch import scratch_database
from api.tests.purchasing.settlement_seed import accrual_payment_lines, payment_rows, seed_company_with_method, seed_supplier_invoice, seed_voucher
from api.tests.purchasing.test_pg_link_supplier_invoice_voucher_kontantmetod import equals, invoice_state, journal_fingerprint, matches
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio


async def invoice(session: AsyncSession, company: Seeded, total: int, **kwargs: Any) -> UUID:
  return await seed_supplier_invoice(session, company, total=total, **kwargs)


async def voucher(session: AsyncSession, company: Seeded, lines: list[Line], *, entry_date: date = date(2026, 4, 28), source_type: str = "manual") -> UUID:
  return await seed_voucher(session, company, lines, entry_date=entry_date, source_type=source_type, description="Leverantörsbetalning")


def cash_lines(amount: int) -> list[Line]:
  """Kontantmetoden: the cost against the bank account, no 244x line at all."""
  return [Line("4010", debit_amount=amount), Line("1930", credit_amount=amount)]


async def link(session: AsyncSession, company: Seeded, invoice_id: UUID, voucher_id: UUID, amount: str | int | None = None) -> dict[str, Any]:
  """The link with a stated share (`amount`), or without one when it is omitted."""
  share = None if amount is None else Decimal(amount)
  return await link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, company.user_id, company.company_id, None, share)


async def linked_on_voucher(session: AsyncSession, voucher_id: UUID) -> Decimal:
  """What the payment rows pointing at a verifikat add up to."""
  return await scalar(session, "SELECT COALESCE(SUM(amount), 0) FROM supplier_invoice_payments WHERE journal_entry_id = :je", je=voucher_id)


async def insert_payment_row(session: AsyncSession, company: Seeded, invoice_id: UUID, voucher_id: UUID, amount: int, currency: str) -> None:
  """A row written outside the link, as mark-paid and the batch allocation write theirs."""
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
      VALUES (:u, :c, :si, '2026-04-28', :amount, :currency, :je)
    """),
    {"u": company.user_id, "c": company.company_id, "si": invoice_id, "amount": amount, "currency": currency, "je": voucher_id},
  )


async def reskontra_against_2440(session: AsyncSession, company_id: UUID) -> tuple[Decimal, Decimal]:
  """The two figures the leverantörsreskontra is reconciled on: the remainder of every open supplier invoice, and the
  balance of 2440 (credits less debits) over posted and reversed entries."""
  row = (
    await session.execute(
      text("""
        SELECT
          (SELECT COALESCE(SUM(remaining_amount), 0) FROM supplier_invoices
            WHERE company_id = :c AND status IN ('registered', 'approved', 'partially_paid', 'overdue')),
          (SELECT COALESCE(SUM(l.credit_amount - l.debit_amount), 0)
             FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
            WHERE je.company_id = :c AND je.status IN ('posted', 'reversed') AND l.account_number = '2440')
      """),
      {"c": company_id},
    )
  ).one()
  return row[0], row[1]


@dataclass(frozen=True)
class Cutover:
  company: Seeded
  invoice_id: UUID
  payment: UUID


async def seed_cutover(session: AsyncSession) -> Cutover:
  """A company that came in by SIE: 4 000 kr of the 2440 opening balance is a supplier debt from the old system with no
  invoice here. A new invoice of 1 250 kr is registered, and one bank debit of 5 250 kr, one verifikat, pays both."""
  company = await seed_company_with_method(session, "accrual")
  await voucher(
    session,
    company,
    [Line("1930", debit_amount=10000), Line("2440", credit_amount=4000), Line("2099", credit_amount=6000)],
    entry_date=date(2026, 1, 1),
    source_type="opening_balance",
  )
  registration = await voucher(
    session,
    company,
    [Line("4010", debit_amount=1000), Line("2641", debit_amount=250), Line("2440", credit_amount=1250)],
    entry_date=date(2026, 4, 1),
    source_type="supplier_invoice_registered",
  )
  invoice_id = await invoice(session, company, 1250, registration_entry_id=registration)
  return Cutover(company, invoice_id, await voucher(session, company, accrual_payment_lines(5250)))


class TestOneBankPaymentAnOldSkuldAndANewInvoice:
  async def test_without_a_stated_share_the_verifikat_is_still_refused(self, session: AsyncSession) -> None:
    c = await seed_cutover(session)

    equals(
      await link(session, c.company, c.invoice_id, c.payment),
      {"ok": False, "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"ap_debit": 5250, "remaining": 1250}},
    )
    assert await payment_rows(session, c.invoice_id) == []
    # The invoice stays open although the bank payment is booked, so the reskontra can never agree with 2440.
    assert await reskontra_against_2440(session, c.company.company_id) == (1250, 0)

  async def test_the_stated_share_settles_the_invoice_writes_no_journal_and_the_reskontra_agrees_with_2440(self, session: AsyncSession) -> None:
    c = await seed_cutover(session)
    journal_before = await journal_fingerprint(session, c.company.company_id)

    matches(
      await link(session, c.company, c.invoice_id, c.payment, 1250),
      {
        "ok": True,
        "invoice_status": "paid",
        "paid_amount": 1250,
        "remaining_amount": 0,
        "payment_amount": 1250,
        "journal_entry_id": str(c.payment),
        "settlement_side": "ap_debit",
        # The old skuld's 4 000 kr stay on the verifikat: they have no invoice here, so nothing ever links them.
        "voucher_remaining": 4000,
        "fx_journal_entry_id": None,
      },
    )
    matches(await invoice_state(session, c.invoice_id), {"status": "paid", "paid_amount": 1250, "remaining_amount": 0})
    rows = await payment_rows(session, c.invoice_id)
    assert [(r["amount"], r["currency"], r["payment_date"], r["journal_entry_id"], r["payment_exchange_rate"]) for r in rows] == [
      (1250, "SEK", "2026-04-28", c.payment, None)
    ]
    assert await journal_fingerprint(session, c.company.company_id) == journal_before
    assert await reskontra_against_2440(session, c.company.company_id) == (0, 0)

  async def test_once_the_old_invoice_is_registered_too_the_rest_of_the_verifikat_settles_it(self, session: AsyncSession) -> None:
    c = await seed_cutover(session)
    old = await invoice(session, c.company, 4000)

    assert (await link(session, c.company, c.invoice_id, c.payment, 1250))["ok"] is True
    matches(await link(session, c.company, old, c.payment), {"ok": True, "invoice_status": "paid", "payment_amount": 4000, "voucher_remaining": 0})
    assert await linked_on_voucher(session, c.payment) == 5250


class TestSeveralInvoicesOnOne244xVerifikat:
  async def test_two_invoices_each_take_their_share_and_a_third_finds_nothing_left(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    a = await invoice(session, company, 1250)
    b = await invoice(session, company, 2000)
    c = await invoice(session, company, 500)
    voucher_id = await voucher(session, company, accrual_payment_lines(3250))

    matches(await link(session, company, a, voucher_id, 1250), {"ok": True, "invoice_status": "paid", "payment_amount": 1250, "voucher_remaining": 2000})
    matches(await link(session, company, b, voucher_id, 2000), {"ok": True, "invoice_status": "paid", "payment_amount": 2000, "voucher_remaining": 0})
    equals(
      await link(session, company, c, voucher_id, 500),
      {"ok": False, "code": "LINK_SI_VOUCHER_FULLY_ALLOCATED", "details": {"ap_debit": 3250, "already_linked": 3250}},
    )
    assert await linked_on_voucher(session, voucher_id) == 3250
    assert (await invoice_state(session, c))["status"] == "registered"

  async def test_what_is_left_links_without_a_stated_share_when_it_fits_inside_the_invoice(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    a = await invoice(session, company, 1250)
    b = await invoice(session, company, 2000)
    voucher_id = await voucher(session, company, accrual_payment_lines(3250))

    assert (await link(session, company, a, voucher_id, 1250))["ok"] is True
    matches(await link(session, company, b, voucher_id), {"ok": True, "invoice_status": "paid", "payment_amount": 2000, "voucher_remaining": 0})

  async def test_what_is_left_is_still_refused_without_a_stated_share_when_it_is_more_than_the_invoice_needs(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    a = await invoice(session, company, 1250)
    small = await invoice(session, company, 500)
    voucher_id = await voucher(session, company, accrual_payment_lines(3250))

    assert (await link(session, company, a, voucher_id, 1250))["ok"] is True
    # What the verifikat has left, not its whole debit.
    equals(
      await link(session, company, small, voucher_id),
      {"ok": False, "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"ap_debit": 2000, "remaining": 500}},
    )

  async def test_a_share_smaller_than_the_invoice_is_a_part_payment_and_leaves_the_rest_of_the_verifikat(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, accrual_payment_lines(3250))

    matches(
      await link(session, company, invoice_id, voucher_id, 400),
      {"ok": True, "invoice_status": "partially_paid", "paid_amount": 400, "remaining_amount": 850, "payment_amount": 400, "voucher_remaining": 2850},
    )

  async def test_counts_rows_other_writers_left_on_the_verifikat_whichever_path_wrote_them(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    other = await invoice(session, company, 2000)
    voucher_id = await voucher(session, company, accrual_payment_lines(3250))
    await insert_payment_row(session, company, other, voucher_id, 2000, "SEK")
    invoice_id = await invoice(session, company, 1500)

    equals(
      await link(session, company, invoice_id, voucher_id, 1500),
      {
        "ok": False,
        "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
        "details": {"amount": 1500, "available": 1250, "ap_debit": 3250, "already_linked": 2000},
      },
    )
    matches(
      await link(session, company, invoice_id, voucher_id, 1250),
      {"ok": True, "invoice_status": "partially_paid", "payment_amount": 1250, "voucher_remaining": 0},
    )


class TestWhatAStatedShareMayNotBe:
  async def test_more_than_the_invoice_has_left(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, accrual_payment_lines(5250))

    equals(
      await link(session, company, invoice_id, voucher_id, "1250.01"),
      {"ok": False, "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"amount": Decimal("1250.01"), "remaining": 1250}},
    )
    assert await payment_rows(session, invoice_id) == []
    assert (await invoice_state(session, invoice_id))["status"] == "registered"

  async def test_more_than_the_verifikat_holds(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, accrual_payment_lines(800))

    equals(
      await link(session, company, invoice_id, voucher_id, 1250),
      {
        "ok": False,
        "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
        "details": {"amount": 1250, "available": 800, "ap_debit": 800, "already_linked": 0},
      },
    )
    assert await payment_rows(session, invoice_id) == []

  @pytest.mark.parametrize("amount", ["0", "-1250", "0.004", "NaN"])
  async def test_zero_negative_below_one_ore_or_not_a_number(self, session: AsyncSession, amount: str) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, accrual_payment_lines(5250))

    matches(await link(session, company, invoice_id, voucher_id, amount), {"ok": False, "code": "LINK_SI_VOUCHER_AMOUNT_INVALID"})
    assert await payment_rows(session, invoice_id) == []

  async def test_is_read_to_the_ore(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, accrual_payment_lines(5250))

    matches(
      await link(session, company, invoice_id, voucher_id, "1250.004"),
      {"ok": True, "invoice_status": "paid", "payment_amount": 1250, "voucher_remaining": 4000},
    )


class TestAShareOfA19xxCredit:
  """Kontantmetoden: the 19xx credit takes a share the same way."""

  async def test_one_payout_that_paid_two_purchases_settles_each_invoice_with_its_share(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    a = await invoice(session, company, 1250)
    b = await invoice(session, company, 4000)
    voucher_id = await voucher(session, company, cash_lines(5250))
    journal_before = await journal_fingerprint(session, company.company_id)

    equals(
      await link(session, company, a, voucher_id),
      {"ok": False, "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"bank_credit": 5250, "remaining": 1250}},
    )
    matches(
      await link(session, company, a, voucher_id, 1250),
      {
        "ok": True,
        "invoice_status": "paid",
        "payment_amount": 1250,
        "settlement_side": "bank_credit",
        "voucher_remaining": 4000,
        "fx_journal_entry_id": None,
      },
    )
    matches(await link(session, company, b, voucher_id), {"ok": True, "invoice_status": "paid", "payment_amount": 4000, "voucher_remaining": 0})
    assert await journal_fingerprint(session, company.company_id) == journal_before

  async def test_names_the_19xx_side_when_the_share_is_more_than_the_payout_has_left(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    a = await invoice(session, company, 1250)
    b = await invoice(session, company, 4500)
    voucher_id = await voucher(session, company, cash_lines(5250))

    assert (await link(session, company, a, voucher_id, 1250))["ok"] is True
    equals(
      await link(session, company, b, voucher_id, 4500),
      {
        "ok": False,
        "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
        "details": {"amount": 4500, "available": 4000, "bank_credit": 5250, "already_linked": 1250},
      },
    )


async def seed_voucher_with_labelled_payable_line(session: AsyncSession, company: Seeded, *, sek_amount: int, currency: str, amount_in_currency: int) -> UUID:
  """A posted payment whose 244x debit carries document-currency metadata: draft, lines, post, so every guard stays on."""
  entry_id = await insert_draft_journal_entry(session, company, entry_date=date(2026, 4, 28), description="Leverantörsbetalning", voucher_number=1)
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency, sort_order)
      VALUES (:je, '2440', :sek, 0, :currency, :aic, 0), (:je, '1930', 0, :sek, 'SEK', NULL, 1)
    """),
    {"je": entry_id, "sek": sek_amount, "currency": currency, "aic": amount_in_currency},
  )
  await post(session, entry_id)
  return entry_id


class TestAShareAndAForeignInvoice:
  async def test_a_verifikat_whose_244x_debit_is_in_the_invoice_currency_takes_a_share_with_no_kursdifferens(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    # 300 EUR left the books on one verifikat; this invoice is 100 EUR of it.
    invoice_id = await invoice(session, company, 100, currency="EUR", exchange_rate=11)
    voucher_id = await seed_voucher_with_labelled_payable_line(session, company, sek_amount=3300, currency="EUR", amount_in_currency=300)
    journal_before = await journal_fingerprint(session, company.company_id)

    equals(
      await link(session, company, invoice_id, voucher_id),
      {"ok": False, "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"ap_debit": 300, "remaining": 100}},
    )
    matches(
      await link(session, company, invoice_id, voucher_id, 100),
      {"ok": True, "invoice_status": "paid", "payment_amount": 100, "currency": "EUR", "voucher_remaining": 200, "fx_journal_entry_id": None},
    )
    assert [(r["amount"], r["currency"], r["payment_exchange_rate"]) for r in await payment_rows(session, invoice_id)] == [(100, "EUR", None)]
    assert await journal_fingerprint(session, company.company_id) == journal_before

  async def test_a_kronor_verifikat_takes_no_share_of_a_foreign_invoice(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 100, currency="EUR", exchange_rate=11)
    # 1 100 kr of this payout are the invoice at its own rate; nothing in the books says how many were actually paid.
    voucher_id = await voucher(session, company, accrual_payment_lines(5250))
    journal_before = await journal_fingerprint(session, company.company_id)

    assert await link(session, company, invoice_id, voucher_id, 100) == {
      "ok": False,
      "code": "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
      "details": {"invoice_currency": "EUR", "line_currency": "SEK", "reason": "amount_needs_invoice_currency"},
    }
    assert await payment_rows(session, invoice_id) == []
    assert await journal_fingerprint(session, company.company_id) == journal_before

  async def test_a_kronor_verifikat_that_settles_the_whole_foreign_invoice_still_does_without_a_share(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 100, currency="EUR", exchange_rate=11)
    voucher_id = await voucher(session, company, accrual_payment_lines(1130))
    await insert_accounts(session, company.company_id, company.user_id, "2440", "7960")

    result = await link(session, company, invoice_id, voucher_id)

    matches(result, {"ok": True, "invoice_status": "paid", "payment_amount": 100, "voucher_remaining": 0})
    # Paid 1 130 kr for a skuld carried at 1 100 kr: the 30 kr kursförlust is its own verifikat.
    lines = await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :je ORDER BY sort_order"),
      {"je": result["fx_journal_entry_id"]},
    )
    assert [tuple(r) for r in lines] == [("7960", 30, 0), ("2440", 0, 30)]

  async def test_a_244x_verifikat_whose_rows_are_in_another_currency_has_no_readable_capacity(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    voucher_id = await voucher(session, company, accrual_payment_lines(5250))
    eur = await invoice(session, company, 100, currency="EUR", exchange_rate=11)
    # A batch allocation writes one row per invoice in the invoice's currency: its kronor cannot be read off it.
    await insert_payment_row(session, company, eur, voucher_id, 100, "EUR")
    sek = await invoice(session, company, 1250)

    assert await link(session, company, sek, voucher_id, 1250) == {
      "ok": False,
      "code": "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
      "details": {"invoice_currency": "SEK", "reason": "voucher_settles_other_currency"},
    }


class TestOneFunctionOldCallersIntact:
  async def test_no_sql_function_is_left_and_the_share_is_the_sixth_defaulted_argument(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = 'link_supplier_invoice_to_voucher'") == 0
    _session, *arguments = inspect.signature(link_supplier_invoice_to_voucher).parameters.values()
    assert [p.name for p in arguments[:6]] == ["supplier_invoice_id", "journal_entry_id", "user_id", "company_id", "notes", "amount"]
    assert arguments[5].default is None

  async def test_five_positional_arguments_still_resolve(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250))

    result = await link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, company.user_id, company.company_id, "Provider migration")

    matches(result, {"ok": True, "invoice_status": "paid", "payment_amount": 1250})
    assert [r["notes"] for r in await payment_rows(session, invoice_id)] == ["Provider migration"]


# ── The race: two connections that really commit ──────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "link_supplier_invoice_share") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_link_supplier_invoice_share", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


class TestConcurrentShares:
  async def test_two_invoices_reaching_for_the_last_of_one_verifikat_never_exceed_it(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      company = await seed_company_with_method(seed, "accrual")
      a = await invoice(seed, company, 1500)
      b = await invoice(seed, company, 1500)
      voucher_id = await voucher(seed, company, accrual_payment_lines(2000))
      await seed.commit()

    async def link_and_commit(invoice_id: UUID) -> dict[str, Any]:
      async with AsyncSession(scratch_engine, expire_on_commit=False) as s:
        await s.execute(text("SET LOCAL statement_timeout = '10s'"))
        result = await link(s, company, invoice_id, voucher_id, 1500)
        await s.commit()
        return result

    results = await asyncio.gather(link_and_commit(a), link_and_commit(b))

    assert len([r for r in results if r["ok"]]) == 1
    equals(
      next(r for r in results if not r["ok"]),
      {
        "ok": False,
        "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
        "details": {"amount": 1500, "available": 500, "ap_debit": 2000, "already_linked": 1500},
      },
    )
    async with AsyncSession(scratch_engine) as check:
      assert await linked_on_voucher(check, voucher_id) == 1500
