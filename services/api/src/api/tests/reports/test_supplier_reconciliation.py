"""Port of src/lib/reports/__tests__/supplier-reconciliation.test.ts, over real supplier invoices and verifikat where the TS had a
JS twin of the RPC and a mocked closingBalanceOf."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.reports import reskontra_balance_date, supplier_ledger, supplier_reconciliation
from api.reports.supplier_reconciliation import generate_supplier_reconciliation
from api.tests.reports.conftest import Books
from api.tests.reports.reskontra_rows import write_rows

pytestmark = pytest.mark.asyncio

type Row = dict[str, Any]


@pytest.fixture(autouse=True)
def today(monkeypatch: pytest.MonkeyPatch) -> None:
  """The books' year 2026 is running."""
  for module in (supplier_ledger, reskontra_balance_date):
    monkeypatch.setattr(module, "today_iso_stockholm", lambda: "2026-10-10")


def invoice(total: float, **columns: Any) -> Row:
  return {"total": total, **columns}


async def booked(books: Books, credit: float, debit: float = 0, account: str = "2440") -> None:
  """The year's verifikat on the account."""
  if credit:
    await books.verifikat("2026-02-01", ("4010", credit, 0), (account, 0, credit))
  if debit:
    await books.verifikat("2026-03-01", (account, debit, 0), ("1930", 0, debit))


async def reconcile(books: Books, invoices: list[Row], credit: float = 0, debit: float = 0) -> dict[str, Any]:
  await write_rows(books, {"supplier_invoices": invoices})
  await booked(books, credit, debit)
  return await generate_supplier_reconciliation(books.session, books.company_id, str(books.period_id))


def figures(result: dict[str, Any]) -> tuple[Any, ...]:
  return tuple(result[key] for key in ("supplier_ledger_total", "account_2440_balance", "difference", "is_reconciled"))


class TestSupplierReconciliation:
  async def test_reconciled_when_the_ledger_matches_2440(self, books: Books) -> None:
    assert figures(await reconcile(books, [invoice(5000), invoice(3000)], 10000, 2000)) == (8000, 8000, 0, True)

  async def test_reads_2440_of_this_year_and_nothing_else(self, books: Books) -> None:
    await booked(books, 99, account="2441")
    await booked(books, 77, account="2890")
    next_year = await books.insert("fiscal_periods", name="2027", period_start="2027-01-01", period_end="2027-12-31")
    await books.verifikat("2027-01-10", ("4010", 55, 0), ("2440", 0, 55), fiscal_period_id=next_year)
    assert figures(await reconcile(books, [], 1000)) == (0, 1000, -1000, False)

  async def test_counts_the_opening_balance_carried_from_earlier_years(self, books: Books) -> None:
    """crm#1296: 6 000 from last year and 2 000 of this year close at 8 000."""
    last_year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
    await books.verifikat("2025-11-01", ("4010", 6000, 0), ("2440", 0, 6000), fiscal_period_id=last_year)
    assert figures(await reconcile(books, [invoice(6000, invoice_date="2025-11-01"), invoice(2000)], 2000)) == (8000, 8000, 0, True)

  async def test_a_failed_balance_read_fails_the_reconciliation(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supplier_reconciliation, "closing_balance_of", AsyncMock(side_effect=RuntimeError("get_trial_balance_aggregates failed")))
    with pytest.raises(RuntimeError, match="get_trial_balance_aggregates failed"):
      await reconcile(books, [invoice(1000)])

  async def test_detects_a_difference(self, books: Books) -> None:
    assert figures(await reconcile(books, [invoice(5000)], 7000)) == (5000, 7000, -2000, False)

  async def test_zero_balances_without_data(self, books: Books) -> None:
    assert figures(await reconcile(books, [])) == (0, 0, 0, True)

  async def test_a_company_without_supplier_invoices(self, books: Books) -> None:
    assert figures(await reconcile(books, [], 3000)) == (0, 3000, -3000, False)

  async def test_the_balance_is_credit_minus_debit(self, books: Books) -> None:
    assert (await reconcile(books, [], 15000, 8000))["account_2440_balance"] == 7000

  async def test_converts_foreign_currency_to_kronor(self, books: Books) -> None:
    """225 EUR and 1 000 SEK were once reported as 1 225 against 3 475 on 2440."""
    result = await reconcile(books, [invoice(225, currency="EUR", exchange_rate=11), invoice(1000)], 3475)
    assert figures(result) == (3475, 3475, 0, True)
    assert result["unconverted_fx_count"] == 0

  async def test_an_invoice_without_a_rate_leaves_it_unreconciled(self, books: Books) -> None:
    """The numbers match, but a row was left out: BFL 5 kap wants the year not stamped Avstämd."""
    result = await reconcile(books, [invoice(100, currency="EUR"), invoice(1000)], 1000)
    assert result["unconverted_fx_count"] == 1
    assert figures(result) == (1000, 1000, 0, False)

  async def test_rounds_to_ore(self, books: Books) -> None:
    result = await reconcile(books, [invoice(33.33), invoice(33.34)], 66.67)
    assert [str(result["supplier_ledger_total"]), str(result["account_2440_balance"])] == ["66.67", "66.67"]
    assert (result["difference"], result["is_reconciled"]) == (0, True)


class TestOnTheYearsBalansdag:
  async def past_year(self, books: Books, year: int, invoices: list[Row], payment: Row, credit: float = 0) -> dict[str, Any]:
    period = await books.insert("fiscal_periods", name=str(year), period_start=f"{year}-01-01", period_end=f"{year}-12-31")
    if credit:
      await books.verifikat(f"{year}-11-01", ("4010", credit, 0), ("2440", 0, credit), fiscal_period_id=period)
    await write_rows(books, {"supplier_invoices": invoices, "supplier_invoice_payments": [payment]})
    return await generate_supplier_reconciliation(books.session, books.company_id, period)

  async def test_reads_the_invoices_open_on_the_last_day_of_a_past_year(self, books: Books) -> None:
    """B was open at year end and paid in January; A is dated after the year."""
    invoices = [
      invoice(500, id="b", invoice_date="2025-11-01", due_date="2025-12-01", status="paid", paid_amount=500, paid_at="2026-01-10T00:00:00Z"),
      invoice(1000, id="a", invoice_date="2026-01-15", due_date="2026-02-15"),
    ]
    result = await self.past_year(books, 2025, invoices, {"supplier_invoice_id": "b", "payment_date": "2026-01-10", "amount": 500}, 500)
    assert result["as_of_date"] == "2025-12-31"
    assert figures(result) == (500, 500, 0, True)

  async def euro_invoice(self, books: Books, invoice_date: str, due_date: str, paid: str) -> dict[str, Any]:
    dates = {"invoice_date": invoice_date, "due_date": due_date, "paid_at": f"{paid}T00:00:00Z"}
    row = invoice(100, id="eur", status="paid", paid_amount=100, currency="EUR", exchange_rate=None, **dates)
    return await self.past_year(books, 2024, [row], {"supplier_invoice_id": "eur", "payment_date": paid, "amount": 100})

  async def test_leaves_out_a_foreign_invoice_without_a_rate_settled_by_then(self, books: Books) -> None:
    result = await self.euro_invoice(books, "2024-03-01", "2024-04-01", "2024-04-01")
    assert figures(result) == (0, 0, 0, True)
    assert result["unconverted_fx_count"] == 0

  async def test_still_counts_one_open_on_the_balansdag(self, books: Books) -> None:
    result = await self.euro_invoice(books, "2024-11-01", "2024-12-01", "2025-01-10")
    assert (result["unconverted_fx_count"], result["is_reconciled"]) == (1, False)
