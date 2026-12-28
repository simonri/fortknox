"""Port of tests/pg/link-invoice-voucher-share.pg.test.ts (20261026007000_link_invoice_to_voucher_share, crm#1434), against
api.invoices.voucher_matching.link_invoice_to_voucher_rpc.

One verifikat often clears several kundfordringar: a bankgiro bundle, or a kundförlust booked for several invoices at once.
`amount` states the share that settles this invoice. The payment rows pointing at one verifikat never add up to more than
its settlement side, nothing is split on a guess, and a share is refused where the verifikat is not in the invoice's
currency.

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
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.kontantmetod_carry import CashCompany, insert_customer_invoice, next_seq, seed_cash_company
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, scalar
from api.tests.fixtures.scratch import scratch_database
from api.tests.purchasing.test_pg_link_supplier_invoice_voucher_kontantmetod import equals, journal_fingerprint, matches
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio


async def invoice(session: AsyncSession, company: CashCompany, total: int, *, currency: str = "SEK", exchange_rate: Decimal | None = None) -> UUID:
  return await insert_customer_invoice(
    session,
    company,
    subtotal=total,
    vat=0,
    invoice_date=date(2026, 2, 1),
    currency=currency,
    exchange_rate=exchange_rate,
    total_sek=total * (exchange_rate or Decimal(1)),
  )


def loss_lines(total: int) -> list[Line]:
  """A konstaterad kundförlust for several invoices, booked as one verifikat."""
  vat = Decimal(total) / 5
  return [Line("6351", debit_amount=total - vat), Line("2611", debit_amount=vat), Line("1510", credit_amount=total)]


def bundle_lines(total: int) -> list[Line]:
  """A bankgiro bundle that pays several invoices: one deposit, one 1510 credit."""
  return [Line("1930", debit_amount=total), Line("1510", credit_amount=total)]


def cash_deposit_lines(total: int) -> list[Line]:
  """Kontantmetoden: one deposit for several never-booked invoices, no 151x line."""
  vat = Decimal(total) / 5
  return [Line("1930", debit_amount=total), Line("3001", credit_amount=total - vat), Line("2611", credit_amount=vat)]


async def voucher(session: AsyncSession, company: CashCompany, lines: list[Line], *, entry_date: date = date(2026, 6, 30), source_type: str = "manual") -> UUID:
  return await insert_posted_journal_entry(
    session,
    company.seeded,
    voucher_number=next_seq() % 1_000_000_000,
    entry_date=entry_date,
    description="Konstaterade kundförluster",
    source_type=source_type,
    lines=lines,
  )


async def link(session: AsyncSession, company: CashCompany, invoice_id: UUID, voucher_id: UUID, amount: str | int | None = None) -> dict[str, Any]:
  """The link with a stated share (`amount`), or without one when it is omitted."""
  share = None if amount is None else Decimal(amount)
  return await link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, company.user_id, company.company_id, None, share)


async def payment_rows(session: AsyncSession, invoice_id: UUID) -> list[tuple[Any, ...]]:
  """(amount, currency, payment_date, journal_entry_id) of each payment row."""
  rows = await session.execute(
    text("SELECT amount, currency, payment_date, journal_entry_id FROM invoice_payments WHERE invoice_id = :i ORDER BY created_at"), {"i": invoice_id}
  )
  return [tuple(row) for row in rows]


async def invoice_status(session: AsyncSession, invoice_id: UUID) -> str:
  return await scalar(session, "SELECT status FROM invoices WHERE id = :i", i=invoice_id)


async def linked_on_voucher(session: AsyncSession, voucher_id: UUID) -> Decimal:
  """What the payment rows pointing at a verifikat add up to."""
  return await scalar(session, "SELECT COALESCE(SUM(amount), 0) FROM invoice_payments WHERE journal_entry_id = :je", je=voucher_id)


async def insert_payment_row(session: AsyncSession, company: CashCompany, invoice_id: UUID, voucher_id: UUID, amount: int, currency: str) -> None:
  """A row written outside the link, as a bank match and the batch allocation write theirs."""
  await session.execute(
    text("""
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
      VALUES (:u, :c, :i, '2026-06-30', :amount, :currency, :je)
    """),
    {"u": company.user_id, "c": company.company_id, "i": invoice_id, "amount": amount, "currency": currency, "je": voucher_id},
  )


async def reskontra_against_1510(session: AsyncSession, company_id: UUID) -> tuple[Decimal, Decimal]:
  """The two figures the kundreskontra is reconciled on: the remainder of every open invoice, and the balance of 1510
  (debits less credits) over posted and reversed entries."""
  row = (
    await session.execute(
      text("""
        SELECT
          (SELECT COALESCE(SUM(remaining_amount), 0) FROM invoices
            WHERE company_id = :c AND status IN ('sent', 'overdue', 'partially_paid')),
          (SELECT COALESCE(SUM(l.debit_amount - l.credit_amount), 0)
             FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
            WHERE je.company_id = :c AND je.status IN ('posted', 'reversed') AND l.account_number = '1510')
      """),
      {"c": company_id},
    )
  ).one()
  return row[0], row[1]


@dataclass(frozen=True)
class MigratedLoss:
  company: CashCompany
  a: UUID
  b: UUID
  c: UUID
  loss: UUID


async def seed_migrated_loss(session: AsyncSession) -> MigratedLoss:
  """A migrated company: the three sales came in with the SIE opening balance (1510 debit 2 600 kr), the invoices are in
  the register with no verifikat of their own, and one verifikat in the old system wrote all three off."""
  company = await seed_cash_company(session, "accrual")
  opening = [Line("1510", debit_amount=2600), Line("2099", credit_amount=2600)]
  await voucher(session, company, opening, entry_date=date(2026, 1, 1), source_type="opening_balance")
  a = await invoice(session, company, 1500)
  b = await invoice(session, company, 700)
  c = await invoice(session, company, 400)
  return MigratedLoss(company, a, b, c, await voucher(session, company, loss_lines(2600)))


class TestOneKundforlustVerifikatForThreeMigratedInvoices:
  async def test_without_a_stated_share_the_verifikat_is_still_refused_with_the_details_it_always_had(self, session: AsyncSession) -> None:
    m = await seed_migrated_loss(session)

    equals(
      await link(session, m.company, m.a, m.loss),
      {"ok": False, "code": "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"ar_credit": 2600, "remaining": 1500}},
    )
    assert await payment_rows(session, m.a) == []
    # The state the report describes: the ledger cleared 1510, the register did not.
    assert await reskontra_against_1510(session, m.company.company_id) == (2600, 0)

  async def test_each_invoice_takes_its_share_writes_no_journal_and_the_reskontra_agrees_with_1510(self, session: AsyncSession) -> None:
    m = await seed_migrated_loss(session)
    journal_before = await journal_fingerprint(session, m.company.company_id)

    matches(
      await link(session, m.company, m.a, m.loss, 1500),
      {
        "ok": True,
        "invoice_status": "paid",
        "paid_amount": 1500,
        "remaining_amount": 0,
        "payment_amount": 1500,
        "voucher_remaining": 1100,
        "fx_journal_entry_id": None,
      },
    )
    matches(await link(session, m.company, m.b, m.loss, 700), {"ok": True, "invoice_status": "paid", "payment_amount": 700, "voucher_remaining": 400})
    # The last one fits what is left: no share needed.
    matches(await link(session, m.company, m.c, m.loss), {"ok": True, "invoice_status": "paid", "payment_amount": 400, "voucher_remaining": 0})

    assert await payment_rows(session, m.a) == [(1500, "SEK", date(2026, 6, 30), m.loss)]
    assert await linked_on_voucher(session, m.loss) == 2600
    assert await journal_fingerprint(session, m.company.company_id) == journal_before
    assert await reskontra_against_1510(session, m.company.company_id) == (0, 0)


class TestSeveralInvoicesOnOne151xVerifikat:
  async def test_two_invoices_each_take_their_share_and_a_third_finds_nothing_left(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    a = await invoice(session, company, 1250)
    b = await invoice(session, company, 2000)
    c = await invoice(session, company, 500)
    voucher_id = await voucher(session, company, bundle_lines(3250))

    matches(await link(session, company, a, voucher_id, 1250), {"ok": True, "payment_amount": 1250, "voucher_remaining": 2000})
    matches(await link(session, company, b, voucher_id, 2000), {"ok": True, "payment_amount": 2000, "voucher_remaining": 0})
    equals(
      await link(session, company, c, voucher_id, 500),
      {"ok": False, "code": "LINK_VOUCHER_FULLY_ALLOCATED", "details": {"ar_credit": 3250, "already_linked": 3250}},
    )
    assert await linked_on_voucher(session, voucher_id) == 3250
    assert await invoice_status(session, c) == "sent"

  async def test_a_verifikat_used_in_full_by_one_invoice_no_longer_settles_a_second_one_too(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    a = await invoice(session, company, 1000)
    b = await invoice(session, company, 1000)
    voucher_id = await voucher(session, company, bundle_lines(1000))

    assert (await link(session, company, a, voucher_id))["ok"] is True
    equals(
      await link(session, company, b, voucher_id),
      {"ok": False, "code": "LINK_VOUCHER_FULLY_ALLOCATED", "details": {"ar_credit": 1000, "already_linked": 1000}},
    )
    assert await linked_on_voucher(session, voucher_id) == 1000

  async def test_what_is_left_is_still_refused_without_a_stated_share_when_it_is_more_than_the_invoice_needs(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    a = await invoice(session, company, 1250)
    small = await invoice(session, company, 500)
    voucher_id = await voucher(session, company, bundle_lines(3250))

    assert (await link(session, company, a, voucher_id, 1250))["ok"] is True
    # What the verifikat has left, not its whole credit.
    equals(
      await link(session, company, small, voucher_id),
      {"ok": False, "code": "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"ar_credit": 2000, "remaining": 500}},
    )

  async def test_a_share_smaller_than_the_invoice_is_a_part_settlement_and_leaves_the_rest_of_the_verifikat(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, bundle_lines(3250))

    matches(
      await link(session, company, invoice_id, voucher_id, 400),
      {"ok": True, "invoice_status": "partially_paid", "paid_amount": 400, "remaining_amount": 850, "payment_amount": 400, "voucher_remaining": 2850},
    )

  async def test_counts_rows_other_writers_left_on_the_verifikat_whichever_path_wrote_them(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    other = await invoice(session, company, 2000)
    voucher_id = await voucher(session, company, bundle_lines(3250))
    await insert_payment_row(session, company, other, voucher_id, 2000, "SEK")
    invoice_id = await invoice(session, company, 1500)

    equals(
      await link(session, company, invoice_id, voucher_id, 1500),
      {
        "ok": False,
        "code": "LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
        "details": {"amount": 1500, "available": 1250, "ar_credit": 3250, "already_linked": 2000},
      },
    )
    matches(
      await link(session, company, invoice_id, voucher_id, 1250),
      {"ok": True, "invoice_status": "partially_paid", "payment_amount": 1250, "voucher_remaining": 0},
    )


class TestWhatAStatedShareMayNotBe:
  async def test_more_than_the_invoice_has_left(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, bundle_lines(5250))

    equals(
      await link(session, company, invoice_id, voucher_id, "1250.01"),
      {"ok": False, "code": "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"amount": Decimal("1250.01"), "remaining": 1250}},
    )
    assert await payment_rows(session, invoice_id) == []
    assert await invoice_status(session, invoice_id) == "sent"

  async def test_more_than_the_verifikat_holds(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, bundle_lines(800))

    equals(
      await link(session, company, invoice_id, voucher_id, 1250),
      {
        "ok": False,
        "code": "LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
        "details": {"amount": 1250, "available": 800, "ar_credit": 800, "already_linked": 0},
      },
    )
    assert await payment_rows(session, invoice_id) == []

  @pytest.mark.parametrize("amount", ["0", "-1250", "0.004", "NaN"])
  async def test_zero_negative_below_one_ore_or_not_a_number(self, session: AsyncSession, amount: str) -> None:
    company = await seed_cash_company(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, bundle_lines(5250))

    matches(await link(session, company, invoice_id, voucher_id, amount), {"ok": False, "code": "LINK_VOUCHER_AMOUNT_INVALID"})
    assert await payment_rows(session, invoice_id) == []

  async def test_is_read_to_the_ore(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, bundle_lines(5250))

    matches(
      await link(session, company, invoice_id, voucher_id, "1250.004"),
      {"ok": True, "invoice_status": "paid", "payment_amount": 1250, "voucher_remaining": 4000},
    )


class TestAShareOfA19xxDebit:
  """Kontantmetoden: the 19xx debit takes a share the same way."""

  async def test_one_deposit_that_paid_two_never_booked_invoices_settles_each_with_its_share(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    a = await invoice(session, company, 1250)
    b = await invoice(session, company, 4000)
    voucher_id = await voucher(session, company, cash_deposit_lines(5250))
    journal_before = await journal_fingerprint(session, company.company_id)

    equals(
      await link(session, company, a, voucher_id),
      {"ok": False, "code": "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"ar_credit": 5250, "remaining": 1250}},
    )
    matches(
      await link(session, company, a, voucher_id, 1250),
      {"ok": True, "invoice_status": "paid", "payment_amount": 1250, "voucher_remaining": 4000, "fx_journal_entry_id": None},
    )
    matches(await link(session, company, b, voucher_id), {"ok": True, "invoice_status": "paid", "payment_amount": 4000, "voucher_remaining": 0})
    assert await journal_fingerprint(session, company.company_id) == journal_before

  async def test_names_the_19xx_side_when_the_share_is_more_than_the_deposit_has_left(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "cash")
    a = await invoice(session, company, 1250)
    b = await invoice(session, company, 4500)
    voucher_id = await voucher(session, company, cash_deposit_lines(5250))

    assert (await link(session, company, a, voucher_id, 1250))["ok"] is True
    equals(
      await link(session, company, b, voucher_id, 4500),
      {
        "ok": False,
        "code": "LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
        "details": {"amount": 4500, "available": 4000, "bank_debit": 5250, "already_linked": 1250},
      },
    )


class TestAShareAndAForeignInvoice:
  async def test_a_kronor_verifikat_takes_no_share_of_a_foreign_invoice(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    invoice_id = await invoice(session, company, 100, currency="EUR", exchange_rate=Decimal(11))
    voucher_id = await voucher(session, company, bundle_lines(5250))
    journal_before = await journal_fingerprint(session, company.company_id)

    assert await link(session, company, invoice_id, voucher_id, 100) == {
      "ok": False,
      "code": "LINK_VOUCHER_CURRENCY_MISMATCH",
      "details": {"invoice_currency": "EUR", "line_currency": "SEK", "reason": "amount_needs_invoice_currency"},
    }
    assert await payment_rows(session, invoice_id) == []
    assert await journal_fingerprint(session, company.company_id) == journal_before

  async def test_a_kronor_verifikat_that_settles_the_whole_foreign_invoice_still_does_without_a_share(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    invoice_id = await invoice(session, company, 100, currency="EUR", exchange_rate=Decimal(11))
    voucher_id = await voucher(session, company, bundle_lines(1130))
    await insert_accounts(session, company.company_id, company.user_id, "1510", "3960")

    result = await link(session, company, invoice_id, voucher_id)

    matches(result, {"ok": True, "invoice_status": "paid", "payment_amount": 100, "voucher_remaining": 0})
    # Settled 1 130 kr for a fordran carried at 1 100 kr: the 30 kr kursvinst is its own verifikat.
    lines = await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :je ORDER BY sort_order"),
      {"je": result["fx_journal_entry_id"]},
    )
    assert [tuple(r) for r in lines] == [("1510", 30, 0), ("3960", 0, 30)]

  async def test_a_verifikat_whose_rows_are_in_another_currency_has_no_readable_capacity(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    voucher_id = await voucher(session, company, bundle_lines(5250))
    eur = await invoice(session, company, 100, currency="EUR", exchange_rate=Decimal(11))
    await insert_payment_row(session, company, eur, voucher_id, 100, "EUR")
    sek = await invoice(session, company, 1250)

    assert await link(session, company, sek, voucher_id, 1250) == {
      "ok": False,
      "code": "LINK_VOUCHER_CURRENCY_MISMATCH",
      "details": {"invoice_currency": "SEK", "reason": "voucher_settles_other_currency"},
    }


class TestOneFunctionOldCallersIntact:
  async def test_no_sql_function_is_left_and_the_share_is_the_sixth_defaulted_argument(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = 'link_invoice_to_voucher'") == 0
    _session, *arguments = inspect.signature(link_invoice_to_voucher_rpc).parameters.values()
    assert [p.name for p in arguments[:6]] == ["invoice_id", "journal_entry_id", "user_id", "company_id", "notes", "amount"]
    assert arguments[5].default is None

  async def test_five_positional_arguments_still_resolve(self, session: AsyncSession) -> None:
    company = await seed_cash_company(session, "accrual")
    invoice_id = await invoice(session, company, 1250)
    voucher_id = await voucher(session, company, bundle_lines(1250))

    result = await link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, company.user_id, company.company_id, None)

    matches(result, {"ok": True, "invoice_status": "paid", "payment_amount": 1250, "voucher_remaining": 0})


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "link_invoice_share") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_link_invoice_share", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


class TestConcurrentShares:
  async def test_two_invoices_reaching_for_the_last_of_one_verifikat_never_exceed_it(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      company = await seed_cash_company(seed, "accrual")
      a = await invoice(seed, company, 1500)
      b = await invoice(seed, company, 1500)
      voucher_id = await voucher(seed, company, bundle_lines(2000))
      await seed.commit()

    # Both transactions are open at once: the first holds its link uncommitted until the second has had time to read the
    # verifikat's capacity, which it may only do once the first has committed.
    async with AsyncSession(scratch_engine) as first, AsyncSession(scratch_engine) as second:
      for s in (first, second):
        await s.execute(text("SET LOCAL statement_timeout = '10s'"))
      first_result = await link(first, company, a, voucher_id, 1500)
      waiting = asyncio.create_task(link(second, company, b, voucher_id, 1500))
      done, _ = await asyncio.wait({waiting}, timeout=0.5)
      await first.commit()
      second_result = await waiting
      await second.commit()
    assert not done
    results = [first_result, second_result]

    assert len([r for r in results if r["ok"]]) == 1
    equals(
      next(r for r in results if not r["ok"]),
      {
        "ok": False,
        "code": "LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
        "details": {"amount": 1500, "available": 500, "ar_credit": 2000, "already_linked": 1500},
      },
    )
    async with AsyncSession(scratch_engine) as check:
      assert await linked_on_voucher(check, voucher_id) == 1500
