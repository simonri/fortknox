"""Port of tests/pg/link-supplier-invoice-voucher-owner-paid.pg.test.ts (migration
20261114070000_kontantmetod_purchase_paid_by_owner_links_supplier_invoice, crm#1817), against
api.supplier_invoices.voucher_settlement_rpc.link_supplier_invoice_to_voucher.

Under kontantmetoden a purchase the owner paid with private money is booked Dr cost, Dr 2641 / Cr 2018 (enskild firma) or
Cr 2893 (aktiebolag). That verifikat settles the invoice without writing in the journal, but only when it books a
purchase: an owner's deposit, a cleared skuld, an employee's utlägg (2820) and a 2890 credit are not payments.

supplier_invoice_settlement_line() and supplier_invoice_voucher_books_purchase() are no SQL functions here: the RPC's
port carries them as a predicate over its lines and a query over the verifikat, so the parity cases drive those two. The
other half of the parity, the matcher's settles_on_account and voucher_books_purchase, is invoicing's
(invoicing.delta.17), and runs the same tables once it lands (needs_stub). A line without an account cannot be stored
(NOT NULL), so that case is the matcher's alone. 'neither function is callable by anon' becomes "no SQL function of
either name is left" (PLAN 4.1 step 4).
"""

import importlib
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.invoices.supplier_settlement_side import AP_DEBIT_SIDE, SupplierSettlementSide
from api.supplier_invoices.voucher_settlement_rpc import _settlement_line, _voucher_books_purchase
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, scalar
from api.tests.purchasing.settlement_seed import cash_payment_lines, payment_rows, seed_company_with_method, seed_supplier_invoice, seed_voucher
from api.tests.purchasing.test_pg_link_supplier_invoice_voucher_kontantmetod import invoice_state, journal_fingerprint, link, matches
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

BANK_CREDIT_SIDE = SupplierSettlementSide(side="bank_credit", account_prefix="19", entry_side="credit")
NO_BANK_CREDIT = {"ok": False, "code": "LINK_SI_VOUCHER_NO_BANK_CREDIT"}


async def insert_item(session: AsyncSession, invoice_id: UUID, account: str, amount: int = 1250) -> None:
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_items (supplier_invoice_id, description, quantity, unit_price, line_total, account_number, vat_rate, vat_amount)
      VALUES (:id, 'Rad', 1, :amount, :amount, :account, 0, 0)
    """),
    {"id": invoice_id, "amount": amount, "account": account},
  )


async def invoice(session: AsyncSession, company: Seeded, *, total: int = 1250, line_account: str | None = None, **kwargs: Any) -> UUID:
  invoice_id = await seed_supplier_invoice(session, company, total=total, **kwargs)
  if line_account is not None:
    await insert_item(session, invoice_id, line_account, total)
  return invoice_id


async def voucher(session: AsyncSession, company: Seeded, lines: list[Line]) -> UUID:
  return await seed_voucher(session, company, lines, entry_date=date(2026, 4, 28), source_type="manual", description="Inköp betalt privat av ägaren")


def owner_paid_lines(amount: int, owner_account: str) -> list[Line]:
  """The reported shape: the cost and the ingående moms against the owner's funds."""
  cost, vat, _ = cash_payment_lines(amount, cost_account="6230", vat_account="2641")
  return [cost, vat, Line(owner_account, credit_amount=amount)]


@pytest.mark.asyncio
class TestAKontantmetodPurchaseTheOwnerPaidPrivately:
  @pytest.mark.parametrize("owner_account", ["2018", "2893"])
  async def test_links_dr_cost_dr_2641_cr_owner_and_writes_nothing_in_the_journal(self, session: AsyncSession, owner_account: str) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, owner_paid_lines(1250, owner_account))
    journal_before = await journal_fingerprint(session, company.company_id)

    result = await link(session, company, invoice_id, voucher_id)

    matches(
      result,
      {"ok": True, "invoice_status": "paid", "payment_amount": 1250, "remaining_amount": 0, "settlement_side": "bank_credit", "fx_journal_entry_id": None},
    )
    # The cost and the moms were recognised once, by the verifikat the owner's payment was booked on.
    assert await journal_fingerprint(session, company.company_id) == journal_before
    rows = await payment_rows(session, invoice_id)
    assert [(r["amount"], r["currency"], r["payment_date"], r["journal_entry_id"], r["payment_exchange_rate"]) for r in rows] == [
      (1250, "SEK", "2026-04-28", voucher_id, None)
    ]
    state = await invoice_state(session, invoice_id)
    assert state["status"] == "paid"
    assert state["paid_at"].startswith("2026-04-28 12:00:00")

  async def test_refuses_an_owner_credit_on_a_verifikat_that_books_no_purchase(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company, line_account="6230")
    # Money the owner put into the firm, of the invoice's amount, and another, booked, invoice's skuld the owner paid.
    deposit = await voucher(session, company, [Line("1930", debit_amount=1250), Line("2018", credit_amount=1250)])
    loan = await voucher(session, company, [Line("1930", debit_amount=1250), Line("2893", credit_amount=1250)])
    cleared_skuld = await voucher(session, company, [Line("2440", debit_amount=1250), Line("2893", credit_amount=1250)])

    for voucher_id in (deposit, loan, cleared_skuld):
      assert await link(session, company, invoice_id, voucher_id) == NO_BANK_CREDIT
    assert await payment_rows(session, invoice_id) == []
    assert (await invoice_state(session, invoice_id))["status"] == "registered"

  async def test_does_not_read_an_employee_utlagg_2820_or_a_2890_credit(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    for account in ("2820", "2890"):
      voucher_id = await voucher(session, company, owner_paid_lines(1250, account))
      assert await link(session, company, invoice_id, voucher_id) == NO_BANK_CREDIT

  async def test_reads_a_purchase_on_the_account_the_invoice_line_posts_to_and_only_then(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    cost_invoice = await invoice(session, company, line_account="6230")
    asset_invoice = await invoice(session, company, line_account="1220")
    voucher_id = await voucher(session, company, [Line("1220", debit_amount=1000), Line("2641", debit_amount=250), Line("2893", credit_amount=1250)])

    assert await link(session, company, cost_invoice, voucher_id) == NO_BANK_CREDIT
    matches(await link(session, company, asset_invoice, voucher_id), {"ok": True, "invoice_status": "paid"})

  async def test_a_19xx_credit_is_read_as_before_only_that_part_of_a_verifikat_that_books_no_purchase(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, [Line("2440", debit_amount=1250), Line("1930", credit_amount=800), Line("2018", credit_amount=450)])

    matches(
      await link(session, company, invoice_id, voucher_id),
      {"ok": True, "invoice_status": "partially_paid", "payment_amount": 800, "remaining_amount": 450},
    )

  async def test_sums_the_bank_part_and_the_owner_part_of_one_purchase(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(
      session, company, [Line("6230", debit_amount=1000), Line("2641", debit_amount=250), Line("1930", credit_amount=800), Line("2018", credit_amount=450)]
    )

    matches(await link(session, company, invoice_id, voucher_id), {"ok": True, "invoice_status": "paid", "payment_amount": 1250})

  async def test_an_owner_paid_verifikat_one_invoice_has_used_in_full_cannot_pay_a_second_one(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    first = await invoice(session, company)
    second = await invoice(session, company)
    voucher_id = await voucher(session, company, owner_paid_lines(1250, "2018"))

    matches(await link(session, company, first, voucher_id), {"ok": True, "invoice_status": "paid"})
    matches(await link(session, company, second, voucher_id), {"ok": False, "code": "LINK_SI_VOUCHER_FULLY_ALLOCATED"})
    assert (await invoice_state(session, second))["status"] == "registered"

  async def test_a_foreign_invoice_the_owner_paid_in_kronor_settles_in_full_and_books_no_residual(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company, total=100, currency="EUR", exchange_rate=11.5)
    # Reverse charge on a service bought from another EU country.
    voucher_id = await voucher(
      session,
      company,
      [Line("6230", debit_amount=1160), Line("2645", debit_amount=290), Line("2614", credit_amount=290), Line("2018", credit_amount=1160)],
    )
    journal_before = await journal_fingerprint(session, company.company_id)

    result = await link(session, company, invoice_id, voucher_id)

    matches(result, {"ok": True, "invoice_status": "paid", "payment_amount": 100, "fx_journal_entry_id": None})
    assert await journal_fingerprint(session, company.company_id) == journal_before
    rows = await payment_rows(session, invoice_id)
    assert [(r["amount"], r["currency"], r["journal_entry_id"], r["payment_exchange_rate"]) for r in rows] == [(100, "EUR", voucher_id, None)]

  async def test_faktureringsmetoden_is_unchanged_the_same_verifikat_has_no_244x_debit(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await invoice(session, company)
    voucher_id = await voucher(session, company, owner_paid_lines(1250, "2893"))

    assert await link(session, company, invoice_id, voucher_id) == {"ok": False, "code": "LINK_SI_VOUCHER_NO_AP_DEBIT"}


# ── Parity: the RPC's rules and the matcher's twins, over the same tables ────────────────────────────────────────


def matcher_twin(name: str) -> Callable[..., bool]:
  """settles_on_account / voucher_books_purchase, by name: this branch has the module without them."""
  return getattr(importlib.import_module("api.invoices.supplier_settlement_side"), name)


SETTLEMENT_LINE_CASES = [
  ("bank_credit", "1930", False, True),
  ("bank_credit", "1910", True, True),
  ("bank_credit", "2018", True, True),
  ("bank_credit", "2893", True, True),
  ("bank_credit", "2018", False, False),
  ("bank_credit", "2893", False, False),
  ("bank_credit", "2820", True, False),
  ("bank_credit", "2890", True, False),
  ("bank_credit", "2013", True, False),
  ("bank_credit", "20180", True, False),
  ("bank_credit", "2440", True, False),
  ("ap_debit", "2440", False, True),
  ("ap_debit", "2441", True, True),
  ("ap_debit", "2893", True, False),
  ("ap_debit", "2018", True, False),
  ("ap_debit", "1930", True, False),
]


async def settles(session: AsyncSession, side: str, account: str | None, books_purchase: bool) -> bool:
  """Whether the RPC's query reads a line on `account`."""
  predicate = _settlement_line(side == "bank_credit", books_purchase)
  return await scalar(session, f"SELECT count(*) FROM (VALUES (CAST(:a AS text))) AS l(account_number) WHERE {predicate}", a=account) == 1


class TestSettlementLineParity:
  @pytest.mark.asyncio
  @pytest.mark.parametrize(("side", "account", "books_purchase", "expected"), SETTLEMENT_LINE_CASES)
  async def test_the_rpc_reads_the_line(self, session: AsyncSession, side: str, account: str, books_purchase: bool, expected: bool) -> None:
    assert await settles(session, side, account, books_purchase) is expected

  @pytest.mark.needs_stub("api.invoices.supplier_settlement_side.settles_on_account")
  @pytest.mark.parametrize(("side", "account", "books_purchase", "expected"), SETTLEMENT_LINE_CASES)
  def test_the_matcher_agrees(self, side: str, account: str, books_purchase: bool, expected: bool) -> None:
    settlement_side = BANK_CREDIT_SIDE if side == "bank_credit" else AP_DEBIT_SIDE
    assert matcher_twin("settles_on_account")(settlement_side, account, books_purchase) is expected

  @pytest.mark.asyncio
  async def test_a_missing_account_never_settles(self, session: AsyncSession) -> None:
    for books_purchase in (True, False):
      assert await settles(session, "bank_credit", None, books_purchase) is False

  @pytest.mark.needs_stub("api.invoices.supplier_settlement_side.settles_on_account")
  def test_a_missing_account_never_settles_for_the_matcher(self) -> None:
    assert matcher_twin("settles_on_account")(BANK_CREDIT_SIDE, None, True) is False


type Row = tuple[str | None, int | str, int | str]

INVENTARIE: list[Row] = [("1220", 1000, 0), ("2641", 250, 0), ("2893", 0, 1250)]
BOOKS_PURCHASE_CASES: list[tuple[str, list[Row], list[str], bool]] = [
  ("a cost paid by the owner", [("6230", 1000, 0), ("2641", 250, 0), ("2018", 0, 1250)], [], True),
  ("goods paid by the owner", [("4010", 1250, 0), ("2893", 0, 1250)], [], True),
  ("a class 5 and a class 7 cost", [("5410", 500, 0), ("7610", 500, 0), ("2893", 0, 1000)], [], True),
  ("a class 7 cost alone", [("7610", 1000, 0), ("2893", 0, 1000)], [], True),
  ("an owner deposit", [("1930", 1250, 0), ("2018", 0, 1250)], [], False),
  ("an owner deposit even when 1930 is listed", [("1930", 1250, 0), ("2018", 0, 1250)], ["1930"], False),
  ("a loan from the owner", [("1930", 1250, 0), ("2893", 0, 1250)], [], False),
  ("a skuld the owner cleared", [("2440", 1250, 0), ("2893", 0, 1250)], [], False),
  ("an inventarie, no line on 1220", INVENTARIE, ["6230"], False),
  ("an inventarie on the invoice line's 1220", INVENTARIE, ["1220"], True),
  ("ingående moms alone", [("2641", 250, 0), ("2018", 0, 250)], [], False),
  ("a cost credit only", [("2018", 1250, 0), ("6230", 0, 1250)], [], False),
  ("a zero cost debit", [("6230", 0, 0), ("1930", 100, 0), ("2018", 0, 100)], [], False),
  ("revenue and financial accounts are not costs", [("3001", 100, 0), ("8410", 100, 0), ("2018", 0, 200)], [], False),
  ("interest on the invoice line's 8410", [("8410", 100, 0), ("2018", 0, 100)], ["8410"], True),
  ("amounts as strings", [("6230", "1250.00", "0.00"), ("2018", "0.00", "1250.00")], [], True),
  ("a line without an account", [(None, 100, 0), ("2018", 0, 100)], [], False),
  ("a five-digit cost account (prefix, not arithmetic)", [("62301", 100, 0), ("2018", 0, 100)], [], True),
  ("no lines at all", [], [], False),
]


async def insert_unposted(session: AsyncSession, company: Seeded, rows: list[Row]) -> UUID:
  """The rows as an unposted verifikat, so that a shape no posted one may have can be stored."""
  entry_id = await insert_draft_journal_entry(session, company, entry_date=date(2026, 4, 28))
  for i, (account, debit, credit) in enumerate(rows):
    await session.execute(
      text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order) VALUES (:je, :a, :d, :c, :i)"),
      {"je": entry_id, "a": account, "d": Decimal(debit), "c": Decimal(credit), "i": i},
    )
  return entry_id


class TestBooksPurchaseParity:
  @pytest.mark.asyncio
  @pytest.mark.parametrize(
    ("rows", "line_accounts", "expected"),
    [pytest.param(rows, accounts, expected, id=label) for label, rows, accounts, expected in BOOKS_PURCHASE_CASES if all(r[0] for r in rows)],
  )
  async def test_the_rpc_reads_the_verifikat(self, session: AsyncSession, rows: list[Row], line_accounts: list[str], expected: bool) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await invoice(session, company)
    for account in line_accounts:
      await insert_item(session, invoice_id, account)
    entry_id = await insert_unposted(session, company, rows)

    assert await _voucher_books_purchase(session, str(entry_id), str(invoice_id)) is expected

  @pytest.mark.needs_stub("api.invoices.supplier_settlement_side.voucher_books_purchase")
  @pytest.mark.parametrize(
    ("rows", "line_accounts", "expected"), [pytest.param(rows, accounts, expected, id=label) for label, rows, accounts, expected in BOOKS_PURCHASE_CASES]
  )
  def test_the_matcher_agrees(self, rows: list[Row], line_accounts: list[str], expected: bool) -> None:
    lines = [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in rows]
    assert matcher_twin("voucher_books_purchase")(lines, line_accounts) is expected

  @pytest.mark.asyncio
  async def test_reads_a_missing_verifikat_or_invoice_as_empty(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    entry_id = await insert_unposted(session, company, [("6230", 100, 0), ("2018", 0, 100)])
    assert await _voucher_books_purchase(session, None, None) is False
    assert await _voucher_books_purchase(session, str(entry_id), None) is True

  @pytest.mark.asyncio
  async def test_neither_is_a_sql_function(self, session: AsyncSession) -> None:
    names = ["supplier_invoice_settlement_line", "supplier_invoice_voucher_books_purchase"]
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = ANY(:names)", names=names) == 0
