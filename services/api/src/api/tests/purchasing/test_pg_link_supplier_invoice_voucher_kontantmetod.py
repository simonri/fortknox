"""Port of tests/pg/link-supplier-invoice-voucher-kontantmetod.pg.test.ts (migration
20260921190300_link_supplier_invoice_to_voucher_kontantmetod, issue #2854), against
api.supplier_invoices.voucher_settlement_rpc (supplier_invoice_settlement_side, link_supplier_invoice_to_voucher and
attach_supplier_invoice_settlement_voucher).

Under kontantmetoden the verifikat that pays a supplier invoice is Dr cost, Dr 2641 / Cr 19xx, so the link reads the
19xx credit when the invoice has no registration verifikat. The link on the 19xx side writes a payment row and the
invoice's paid state and nothing in the journal; a capacity rule keeps one 19xx credit from paying more than it did.

Accounted's withUserContext is as_user. The grants half of 'is SECURITY INVOKER: ... anon cannot call it' becomes "no
SQL function of that name is left" (no roles or grants under PLAN 4.1 step 4). 'two invoices reaching for one
verifikat at the same moment' needs two transactions that really commit, so it runs on a scratch database of this
module's own (api.tests.fixtures.scratch).
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.supplier_invoices.service import attach_supplier_invoice_settlement_voucher, link_supplier_invoice_to_voucher, supplier_invoice_settlement_side
from api.tests.fixtures.kontantmetod_carry import carry_supplier_invoice, insert_supplier_invoice, next_seq, seed_cash_company
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, insert_user
from api.tests.fixtures.scratch import scratch_database
from api.tests.purchasing.settlement_seed import (
  accrual_payment_lines,
  cash_payment_lines,
  close_and_lock,
  payment_rows,
  seed_company_with_method,
  seed_posted_cutoff,
  seed_supplier_invoice,
  seed_voucher,
  seed_voucher_with_labelled_bank_line,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

AP_DEBIT = {"settlement_side": "ap_debit", "account_prefix": "244", "entry_side": "debit"}
BANK_CREDIT = {"settlement_side": "bank_credit", "account_prefix": "19", "entry_side": "credit"}


def cash_lines(amount: int) -> list[Line]:
  """Kontantmetoden: the cost and the ingående moms against the bank account."""
  return cash_payment_lines(amount, cost_account="4010", vat_account="2641")


async def voucher(session: AsyncSession, company: Seeded, lines: list[Line], *, entry_date: date = date(2026, 4, 28), source_type: str = "manual") -> UUID:
  return await seed_voucher(session, company, lines, entry_date=entry_date, source_type=source_type)


async def invoice(session: AsyncSession, company: Seeded, **kwargs: Any) -> UUID:
  kwargs.setdefault("total", 1250)
  return await seed_supplier_invoice(session, company, **kwargs)


async def link(session: AsyncSession, company: Seeded, invoice_id: UUID, voucher_id: UUID, user_id: UUID | None = None) -> dict[str, Any]:
  return await link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, user_id or company.user_id, company.company_id, None)


async def invoice_state(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  row = (
    await session.execute(
      text("SELECT status, paid_amount, remaining_amount, paid_at::text AS paid_at FROM supplier_invoices WHERE id = :id"), {"id": invoice_id}
    )
  ).mappings()
  return dict(row.one())


async def journal_fingerprint(session: AsyncSession, company_id: UUID) -> str:
  """Everything the journal holds for a company, as one comparable string."""
  return (
    await session.execute(
      text("""
        SELECT COALESCE(string_agg(
          je.id::text || '|' || je.status || '|' || je.voucher_number || '|' || l.account_number || '|' || l.debit_amount || '|' || l.credit_amount,
          ';' ORDER BY je.id, l.sort_order, l.id), '') AS fp
          FROM journal_entries je JOIN journal_entry_lines l ON l.journal_entry_id = je.id
         WHERE je.company_id = :c
      """),
      {"c": company_id},
    )
  ).scalar_one()


def matches(result: dict[str, Any], expected: dict[str, Any]) -> None:
  """toMatchObject: every expected key, numbers by value."""
  for key, value in expected.items():
    assert key in result, key
    if isinstance(value, dict):
      matches(result[key], value)
    elif isinstance(value, (int, Decimal)) and not isinstance(value, bool):
      assert Decimal(str(result[key])) == Decimal(value), (key, result[key], value)
    else:
      assert result[key] == value, (key, result[key], value)


def equals(result: dict[str, Any], expected: dict[str, Any]) -> None:
  """toEqual: the same keys, compared as matches() does."""
  assert set(result) == set(expected), (sorted(result), sorted(expected))
  matches(result, expected)


class TestSupplierInvoiceSettlementSide:
  async def test_kontantmetoden_with_no_registration_verifikat_the_19xx_credit(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    assert await supplier_invoice_settlement_side(session, invoice_id, company.company_id) == BANK_CREDIT

  async def test_kontantmetoden_with_a_registration_verifikat_the_244x_debit(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    registration = await voucher(
      session, company, [Line("4010", debit_amount=1250), Line("2440", credit_amount=1250)], source_type="supplier_invoice_registered"
    )
    invoice_id = await invoice(session, company, registration_entry_id=registration)
    assert await supplier_invoice_settlement_side(session, invoice_id, company.company_id) == AP_DEBIT

  async def test_faktureringsmetoden_and_a_company_with_no_settings_row_the_244x_debit(self, session: AsyncSession) -> None:
    for method in ("accrual", None):
      company = await seed_company_with_method(session, method)
      invoice_id = await invoice(session, company)
      assert await supplier_invoice_settlement_side(session, invoice_id, company.company_id) == AP_DEBIT

  async def test_answers_nothing_for_an_invoice_of_another_company(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    other = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    assert await supplier_invoice_settlement_side(session, invoice_id, other.company_id) is None

  async def test_a_member_reads_the_side_an_outsider_gets_no_row_and_no_sql_function_is_left(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    outsider = await insert_user(session)

    async with as_user(session, company.user_id):
      as_member = await supplier_invoice_settlement_side(session, invoice_id, company.company_id)
    assert as_member is not None and as_member["settlement_side"] == "bank_credit"

    async with as_user(session, outsider):
      assert await supplier_invoice_settlement_side(session, invoice_id, company.company_id) is None

    count = (await session.execute(text("SELECT count(*) FROM pg_proc WHERE proname = 'supplier_invoice_settlement_side'"))).scalar_one()
    assert count == 0


class TestKontantmetodenThe19xxCredit:
  async def test_links_the_bank_first_verifikat_and_writes_nothing_in_the_journal(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, cash_lines(1250), entry_date=date(2026, 4, 28))
    journal_before = await journal_fingerprint(session, company.company_id)

    result = await link(session, company, invoice_id, voucher_id)

    matches(
      result,
      {"ok": True, "invoice_status": "paid", "payment_amount": 1250, "remaining_amount": 0, "settlement_side": "bank_credit", "fx_journal_entry_id": None},
    )
    # The cost and the moms were recognised once, by the verifikat that moved the money. The link is reskontra only.
    assert await journal_fingerprint(session, company.company_id) == journal_before
    rows = await payment_rows(session, invoice_id)
    assert [(r["amount"], r["currency"], r["payment_date"], r["journal_entry_id"], r["payment_exchange_rate"]) for r in rows] == [
      (1250, "SEK", "2026-04-28", voucher_id, None)
    ]
    state = await invoice_state(session, invoice_id)
    assert state["status"] == "paid"
    assert state["paid_at"].startswith("2026-04-28 12:00:00")

  async def test_refuses_a_verifikat_that_does_not_credit_19xx_naming_the_bank_side(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    # A credit on the owner's private funds (2018, 2893) is a payment; a skuld to the supplier is not.
    no_bank = await voucher(session, company, [Line("4010", debit_amount=1250), Line("2440", credit_amount=1250)])
    # Money coming INTO the bank is not a payment of a supplier invoice.
    refund = await voucher(session, company, [Line("1930", debit_amount=1250), Line("4010", credit_amount=1250)])
    storno = await voucher(session, company, cash_lines(1250), source_type="storno")

    assert await link(session, company, invoice_id, no_bank) == {"ok": False, "code": "LINK_SI_VOUCHER_NO_BANK_CREDIT"}
    assert await link(session, company, invoice_id, refund) == {"ok": False, "code": "LINK_SI_VOUCHER_NO_BANK_CREDIT"}
    assert await link(session, company, invoice_id, storno) == {"ok": False, "code": "LINK_SI_VOUCHER_NO_BANK_CREDIT", "details": {"source_type": "storno"}}
    assert await payment_rows(session, invoice_id) == []

  async def test_records_instalments_as_partial_payments_one_verifikat_each(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    first = await voucher(session, company, cash_lines(500), entry_date=date(2026, 4, 20))
    second = await voucher(session, company, cash_lines(750), entry_date=date(2026, 5, 2))

    matches(await link(session, company, invoice_id, first), {"ok": True, "invoice_status": "partially_paid", "payment_amount": 500, "remaining_amount": 750})
    # A repeated link of the same pair is refused and writes nothing.
    assert await link(session, company, invoice_id, first) == {"ok": False, "code": "LINK_SI_VOUCHER_ALREADY_LINKED"}
    matches(await link(session, company, invoice_id, second), {"ok": True, "invoice_status": "paid", "payment_amount": 750, "remaining_amount": 0})
    matches(await link(session, company, invoice_id, second), {"ok": False, "code": "LINK_SI_VOUCHER_INVOICE_FULLY_PAID"})
    assert [r["amount"] for r in await payment_rows(session, invoice_id)] == [500, 750]

  async def test_refuses_a_payout_larger_than_the_remainder(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company, total=4000)
    batch = await voucher(session, company, cash_lines(10000))

    equals(
      await link(session, company, invoice_id, batch),
      {"ok": False, "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"bank_credit": 10000, "remaining": 4000}},
    )
    assert await payment_rows(session, invoice_id) == []

  async def test_links_in_a_closed_and_locked_year_nothing_is_written_to_it(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, cash_lines(1250))
    await close_and_lock(session, company.fiscal_period_id)
    journal_before = await journal_fingerprint(session, company.company_id)

    assert (await link(session, company, invoice_id, voucher_id))["ok"] is True
    assert await journal_fingerprint(session, company.company_id) == journal_before

  async def test_tenant_guard_an_outsider_session_is_answered_as_if_the_invoice_did_not_exist(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, cash_lines(1250))
    outsider = await insert_user(session)

    async with as_user(session, outsider):
      assert await link(session, company, invoice_id, voucher_id, user_id=outsider) == {"ok": False, "code": "LINK_SI_VOUCHER_INVOICE_NOT_FOUND"}
    assert await payment_rows(session, invoice_id) == []

    # The member's own session links, attributed to the session user whatever user_id says.
    async with as_user(session, company.user_id):
      result = await link(session, company, invoice_id, voucher_id, user_id=outsider)
    assert result["ok"] is True
    assert [r["user_id"] for r in await payment_rows(session, invoice_id)] == [company.user_id]


class TestWhatA19xxCreditHasLeft:
  async def test_refuses_last_months_payment_for_this_months_invoice_of_the_same_amount(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    last_month = await invoice(session, company)
    this_month = await invoice(session, company)
    voucher_id = await voucher(session, company, cash_lines(1250))

    assert (await link(session, company, last_month, voucher_id))["ok"] is True
    equals(
      await link(session, company, this_month, voucher_id),
      {"ok": False, "code": "LINK_SI_VOUCHER_FULLY_ALLOCATED", "details": {"bank_credit": 1250, "already_linked": 1250}},
    )
    assert await payment_rows(session, this_month) == []
    assert (await invoice_state(session, this_month))["status"] == "registered"

  async def test_settles_with_what_is_left_after_settlement_evidence_attached_to_the_same_batch_verifikat(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    batch = await voucher(session, company, cash_lines(10000))
    # A migrated, already settled invoice explains 6 000 of the payout.
    settled = await invoice(session, company, total=6000)
    await session.execute(text("UPDATE supplier_invoices SET status = 'paid', paid_amount = 6000, remaining_amount = 0 WHERE id = :id"), {"id": settled})
    attached = await attach_supplier_invoice_settlement_voucher(session, settled, batch, company.user_id, company.company_id, None, False)
    assert attached["ok"] is True

    open_ = await invoice(session, company, total=4000)
    matches(await link(session, company, open_, batch), {"ok": True, "invoice_status": "paid", "payment_amount": 4000})
    # And now the payout is spent.
    third = await invoice(session, company, total=4000)
    assert (await link(session, company, third, batch))["code"] == "LINK_SI_VOUCHER_FULLY_ALLOCATED"

  async def test_refuses_a_verifikat_whose_rows_are_in_another_currency(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    voucher_id = await voucher(session, company, cash_lines(1250))
    eur = await invoice(session, company, total=100, currency="EUR", exchange_rate=12.5)
    assert (await link(session, company, eur, voucher_id))["ok"] is True

    sek = await invoice(session, company)
    assert await link(session, company, sek, voucher_id) == {
      "ok": False,
      "code": "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
      "details": {"invoice_currency": "SEK", "reason": "voucher_settles_other_currency"},
    }


class TestKontantmetodenAndAForeignInvoice:
  async def test_a_plain_kronor_payout_settles_the_full_remaining_and_books_no_residual_verifikat(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    # 100 EUR at 11.50 = 1 150 kr at the invoice rate; 1 180 kr left the bank.
    invoice_id = await invoice(session, company, total=100, currency="EUR", exchange_rate=11.5)
    voucher_id = await voucher(session, company, cash_lines(1180))
    journal_before = await journal_fingerprint(session, company.company_id)

    result = await link(session, company, invoice_id, voucher_id)

    matches(
      result,
      {
        "ok": True,
        "invoice_status": "paid",
        "payment_amount": 100,
        "settlement_side": "bank_credit",
        "fx_journal_entry_id": None,
        "fx_residual_sek": None,
      },
    )
    assert await journal_fingerprint(session, company.company_id) == journal_before
    [row] = await payment_rows(session, invoice_id)
    assert row["currency"] == "EUR"
    assert row["amount"] == 100
    # The rate column marks a link whose FX fallback trued up a residual against 244x; none can exist here.
    assert row["payment_exchange_rate"] is None

  async def test_still_refuses_a_kronor_payout_far_off_the_invoice_value(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company, total=100, currency="EUR", exchange_rate=11.5)
    voucher_id = await voucher(session, company, cash_lines(100))

    matches(
      await link(session, company, invoice_id, voucher_id),
      {"ok": False, "code": "LINK_SI_VOUCHER_CURRENCY_MISMATCH", "details": {"reason": "fx_deviation_too_large", "expected_sek": 1150, "voucher_sek": 100}},
    )

  async def test_a_kronor_payout_that_already_carries_a_row_cannot_also_settle_a_foreign_invoice_in_full(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    voucher_id = await voucher(session, company, cash_lines(1180))
    sek = await invoice(session, company, total=1180)
    assert (await link(session, company, sek, voucher_id))["ok"] is True

    eur = await invoice(session, company, total=100, currency="EUR", exchange_rate=11.5)
    assert await link(session, company, eur, voucher_id) == {"ok": False, "code": "LINK_SI_VOUCHER_FULLY_ALLOCATED", "details": {"linked_rows": 1}}

  async def test_reads_a_19xx_credit_labelled_in_the_invoice_currency_from_amount_in_currency(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company, total=100, currency="EUR", exchange_rate=11.5)
    voucher_id = await seed_voucher_with_labelled_bank_line(session, company, sek_amount=1180, currency="EUR", amount_in_currency=100)

    matches(await link(session, company, invoice_id, voucher_id), {"ok": True, "invoice_status": "paid", "payment_amount": 100, "fx_journal_entry_id": None})

  async def test_label_guard_a_payout_stamped_with_another_document_currency_belongs_to_another_invoice(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    voucher_id = await seed_voucher_with_labelled_bank_line(session, company, sek_amount=1250, currency="EUR", amount_in_currency=110)

    assert await link(session, company, invoice_id, voucher_id) == {
      "ok": False,
      "code": "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
      "details": {"invoice_currency": "SEK", "line_currency": "EUR"},
    }


class TestAPostedKontantmetodCutoff:
  async def test_refuses_a_link_the_posted_cutoff_would_contradict_on_the_19xx_side(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, cash_lines(1250), entry_date=date(2026, 4, 28))
    await seed_posted_cutoff(session, company, cost_account="4010", amount=1250)

    assert await link(session, company, invoice_id, voucher_id) == {
      "ok": False,
      "code": "LINK_SI_VOUCHER_CUTOFF_ALREADY_POSTED",
      "details": {"voucher_date": "2026-04-28", "invoice_date": "2026-04-01"},
    }
    assert await payment_rows(session, invoice_id) == []

  async def test_does_not_reach_the_244x_side(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250))
    await seed_posted_cutoff(session, company, cost_account="4010", amount=1250)

    assert (await link(session, company, invoice_id, voucher_id))["ok"] is True


class TestThe244xDebitSideIsUnchanged:
  async def test_faktureringsmetoden_dr_cost_cr_1930_is_still_a_non_invoiced_purchase_refused(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, cash_lines(1250))

    assert await link(session, company, invoice_id, voucher_id) == {"ok": False, "code": "LINK_SI_VOUCHER_NO_AP_DEBIT"}

  async def test_faktureringsmetoden_dr_2440_cr_1930_links_with_the_same_payload_plus_settlement_side(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250), entry_date=date(2026, 4, 28))

    result = await link(session, company, invoice_id, voucher_id)
    assert isinstance(result["payment_id"], str)
    equals(
      result,
      {
        "ok": True,
        "payment_id": result["payment_id"],
        "invoice_status": "paid",
        "paid_amount": 1250,
        "remaining_amount": 0,
        "payment_amount": 1250,
        "journal_entry_id": str(voucher_id),
        "currency": "SEK",
        "settlement_side": "ap_debit",
        "voucher_remaining": 0,
        "fx_settled_sek": None,
        "fx_residual_sek": None,
        "fx_journal_entry_id": None,
        "fx_voucher_number": None,
      },
    )

  async def test_faktureringsmetoden_an_overshooting_244x_debit_keeps_its_code_and_its_details_keys(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(5000))

    equals(
      await link(session, company, invoice_id, voucher_id),
      {"ok": False, "code": "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", "details": {"ap_debit": 5000, "remaining": 1250}},
    )

  async def test_kontantmetoden_with_a_registration_verifikat_only_a_244x_debit_clears_it(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    registration = await voucher(
      session,
      company,
      [Line("4010", debit_amount=1000), Line("2641", debit_amount=250), Line("2440", credit_amount=1250)],
      source_type="supplier_invoice_registered",
      entry_date=date(2026, 4, 1),
    )
    invoice_id = await invoice(session, company, registration_entry_id=registration)
    # Booking the cost again against the bank is not the payment of a booked invoice.
    cost_again = await voucher(session, company, cash_lines(1250))
    payment = await voucher(session, company, accrual_payment_lines(1250))

    assert await link(session, company, invoice_id, cost_again) == {"ok": False, "code": "LINK_SI_VOUCHER_NO_AP_DEBIT"}
    matches(await link(session, company, invoice_id, payment), {"ok": True, "invoice_status": "paid", "settlement_side": "ap_debit"})

  async def test_faktureringsmetoden_a_244x_verifikat_one_invoice_has_used_in_full_cannot_pay_a_second_one(self, session: AsyncSession) -> None:
    # The capacity rule holds on the 244x side too (20261011153000).
    company = await seed_company_with_method(session, "accrual")
    a = await invoice(session, company)
    b = await invoice(session, company)
    voucher_id = await voucher(session, company, accrual_payment_lines(1250))

    assert (await link(session, company, a, voucher_id))["ok"] is True
    equals(
      await link(session, company, b, voucher_id),
      {"ok": False, "code": "LINK_SI_VOUCHER_FULLY_ALLOCATED", "details": {"ap_debit": 1250, "already_linked": 1250}},
    )
    assert (await invoice_state(session, b))["status"] == "registered"


class TestASupplierInvoiceCarriedOverTheKontantmetodYearEnd:
  async def test_reads_the_244x_debit_and_links_a_dr_2440_cr_1930_payout_in_the_new_year(self, session: AsyncSession) -> None:
    """The per-invoice carry links the invoice through registration_journal_entry_id, which is what the side rule reads:
    the payout clears the skuld the carry booked, with no moms (#3440)."""
    carried = await seed_cash_company(session)
    invoice_id = await insert_supplier_invoice(session, carried)
    await carry_supplier_invoice(session, carried, invoice_id)

    assert await supplier_invoice_settlement_side(session, invoice_id, carried.company_id) == AP_DEBIT

    voucher_id = await insert_posted_journal_entry(
      session,
      Seeded(carried.user_id, carried.company_id, carried.next_period_id),
      voucher_number=next_seq() % 1_000_000,
      entry_date=date(2027, 2, 10),
      description="Betalning leverantör",
      lines=tuple(accrual_payment_lines(500)),
    )
    result = await link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, carried.user_id, carried.company_id, None)
    matches(result, {"ok": True, "settlement_side": "ap_debit"})


# ── The race: two connections that really commit ──────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "link_supplier_invoice_voucher") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_link_supplier_invoice_voucher", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


class TestConcurrentLinks:
  async def test_two_invoices_reaching_for_one_verifikat_at_the_same_moment_exactly_one_gets_it(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      company = await seed_company_with_method(seed, "cash")
      a = await invoice(seed, company)
      b = await invoice(seed, company)
      voucher_id = await voucher(seed, company, cash_lines(1250))
      await seed.commit()

    async def link_and_commit(invoice_id: UUID) -> dict[str, Any]:
      async with AsyncSession(scratch_engine, expire_on_commit=False) as s:
        await s.execute(text("SET LOCAL statement_timeout = '10s'"))
        result = await link(s, company, invoice_id, voucher_id)
        await s.commit()
        return result

    results = await asyncio.gather(link_and_commit(a), link_and_commit(b))

    assert len([r for r in results if r["ok"]]) == 1
    assert next(r for r in results if not r["ok"])["code"] == "LINK_SI_VOUCHER_FULLY_ALLOCATED"
    async with AsyncSession(scratch_engine) as check:
      total = (
        await check.execute(text("SELECT COALESCE(SUM(amount), 0) FROM supplier_invoice_payments WHERE journal_entry_id = :je"), {"je": voucher_id})
      ).scalar_one()
    assert total == 1250
