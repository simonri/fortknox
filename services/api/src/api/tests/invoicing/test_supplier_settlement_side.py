"""Port of src/lib/invoices/__tests__/supplier-settlement-side.test.ts (7 cases, one an it.each of 3 rows), plus
vouchers_booking_purchase over real verifikat (the TS covers it through the matcher's suites).

resolve_supplier_settlement_side asks purchasing's supplier_invoice_settlement_side function and falls back to the 244x
debit. The function is replaced by what the TS queued as its answer; a failing call is a statement the database
refuses."""

from typing import Any
from uuid import UUID

import pytest
from api.invoices.supplier_settlement_side import (
  AP_DEBIT_SIDE,
  OWNER_PRIVATE_FUNDS_ACCOUNTS,
  SupplierSettlementSide,
  resolve_supplier_settlement_side,
  settles_on_account,
  voucher_books_purchase,
  vouchers_booking_purchase,
)
from api.models.user import User
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def answer(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, *, fail: bool = False) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []

  async def settlement_side(session: AsyncSession, supplier_invoice_id: Any, company_id: Any) -> dict[str, Any] | None:
    calls.append((supplier_invoice_id, company_id))
    if fail:
      await session.execute(text("SELECT supplier_invoice_settlement_side_missing()"))  # function does not exist
    return row

  monkeypatch.setattr(supplier_invoices_service, "supplier_invoice_settlement_side", settlement_side)
  return calls


@pytest.mark.asyncio
async def test_asks_the_database_function_by_invoice_id_and_returns_what_it_says(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  calls = answer(monkeypatch, {"settlement_side": "bank_credit", "account_prefix": "19", "entry_side": "credit"})
  side = await resolve_supplier_settlement_side(session, "company-1", "si-1")
  assert side == SupplierSettlementSide(side="bank_credit", account_prefix="19", entry_side="credit")
  assert calls == [("si-1", "company-1")]


# Falling back to the 244x debit is the behaviour every invoice had before the function existed: a deploy that reaches
# the app before the migration, or a transient read failure, must never widen the search to 19xx on a guess.
@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("row", "fail"),
  [
    pytest.param(None, True, id="the call fails"),
    pytest.param(None, False, id="the invoice is not visible (no row)"),
    pytest.param({"settlement_side": "x", "account_prefix": "30", "entry_side": "credit"}, False, id="the answer is not one of the two sides"),
  ],
)
async def test_falls_back_to_the_244x_debit(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, fail: bool) -> None:
  answer(monkeypatch, row, fail=fail)
  assert await resolve_supplier_settlement_side(session, "company-1", "si-1") == AP_DEBIT_SIDE


class TestSettlesOnAccount:
  """crm#1817: the owner paid a kontantmetod purchase with private money."""

  BANK_CREDIT = SupplierSettlementSide(side="bank_credit", account_prefix="19", entry_side="credit")

  def test_names_the_two_owner_accounts_as_strings(self) -> None:
    assert OWNER_PRIVATE_FUNDS_ACCOUNTS == ("2018", "2893")

  @pytest.mark.parametrize(
    ("account", "books_purchase", "expected"),
    [
      ("1930", False, True),
      ("2018", True, True),
      ("2893", True, True),
      ("2018", False, False),
      ("2820", True, False),
      ("2890", True, False),
      ("2440", True, False),
      (None, True, False),
    ],
  )
  def test_bank_credit_19xx_always_the_owner_accounts_only_on_a_verifikat_that_books_a_purchase(
    self, account: str | None, books_purchase: bool, expected: bool
  ) -> None:
    assert settles_on_account(self.BANK_CREDIT, account, books_purchase) is expected

  @pytest.mark.parametrize(("account", "books_purchase", "expected"), [("2440", False, True), ("2893", True, False), ("1930", True, False)])
  def test_ap_debit_244x_only_whatever_the_verifikat_books(self, account: str, books_purchase: bool, expected: bool) -> None:
    assert settles_on_account(AP_DEBIT_SIDE, account, books_purchase) is expected


def line(account_number: str | None, debit_amount: Any, credit_amount: Any) -> dict[str, Any]:
  return {"account_number": account_number, "debit_amount": debit_amount, "credit_amount": credit_amount}


class TestVoucherBooksPurchase:
  def test_a_debit_on_a_cost_account_books_a_purchase(self) -> None:
    assert voucher_books_purchase([line("6230", 1000, 0), line("2641", 250, 0), line("2018", 0, 1250)], []) is True
    assert voucher_books_purchase([line("4010", "1250.00", "0.00"), line("2893", 0, 1250)], []) is True

  def test_an_owner_deposit_a_cleared_skuld_and_a_cost_credit_do_not(self) -> None:
    assert voucher_books_purchase([line("1930", 1250, 0), line("2018", 0, 1250)], []) is False
    assert voucher_books_purchase([line("2440", 1250, 0), line("2893", 0, 1250)], []) is False
    assert voucher_books_purchase([line("2018", 1250, 0), line("6230", 0, 1250)], []) is False
    assert voucher_books_purchase([], []) is False

  def test_a_debit_on_the_invoice_line_account_counts_never_a_19xx_one(self) -> None:
    assert voucher_books_purchase([line("1220", 1250, 0), line("2893", 0, 1250)], []) is False
    assert voucher_books_purchase([line("1220", 1250, 0), line("2893", 0, 1250)], ["1220"]) is True
    assert voucher_books_purchase([line("1930", 1250, 0), line("2018", 0, 1250)], ["1930"]) is False


@pytest.mark.asyncio
async def test_vouchers_booking_purchase_reads_every_voucher_and_the_invoice_line_accounts(session: AsyncSession, company: UUID, user: User) -> None:
  period = await insert_period(session, company, user.id)

  async def voucher(debit: str, credit: str) -> str:
    entry, _ = await insert_entry(session, company, user.id, period, [(debit, 1250, 0), (credit, 0, 1250)])
    return str(entry)

  cost, inventarie, deposit = await voucher("6230", "2018"), await voucher("1220", "2893"), await voucher("1930", "2018")
  invoice = await insert_supplier_invoice(session, company, user.id)
  ids = [cost, inventarie, deposit]
  assert await vouchers_booking_purchase(session, invoice, ids) == {cost}

  await session.execute(
    text("INSERT INTO supplier_invoice_items (supplier_invoice_id, sort_order, description, account_number) VALUES (:i, 0, 'Dator', '1220')"), {"i": invoice}
  )
  assert await vouchers_booking_purchase(session, invoice, ids) == {cost, inventarie}
  assert await vouchers_booking_purchase(session, invoice, []) == set()
