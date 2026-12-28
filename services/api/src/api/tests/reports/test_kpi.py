"""Ports of src/lib/reports/__tests__/kpi.test.ts and kpi-definitions.test.ts. The two reads run over stored invoices, where the TS
answered them from a JS copy of the SQL."""

from decimal import Decimal
from typing import Any

import pytest
from api.common.db_error import DatabaseError
from api.invoices import reskontra_reads
from api.reports import kpi
from api.reports.kpi_definitions import KPI_DEFINITIONS, dimension_scoped_preferences, get_default_preferences, merge_with_defaults
from api.reports.vat_accounts import VAT_INPUT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def statement(revenue: int, expenses: int = 0, **subtotals: int) -> dict[str, Any]:
  """One expense section per account: k4010=80000."""
  sections = [{"rows": [{"account_number": key.removeprefix("k")}], "subtotal": Decimal(amount)} for key, amount in subtotals.items()]
  return {"total_revenue": Decimal(revenue), "total_expenses": Decimal(expenses), "expense_sections": sections}


def balances(**accounts: int | tuple[int, int]) -> list[dict[str, Any]]:
  """Closing balances: k1930=50000 in debit, negative in credit, or both sides as (debit, credit)."""
  sides = {key.removeprefix("k"): value if isinstance(value, tuple) else (max(value, 0), max(-value, 0)) for key, value in accounts.items()}
  return [{"account_number": account, "closing_debit": Decimal(debit), "closing_credit": Decimal(credit)} for account, (debit, credit) in sides.items()]


async def failing_read(session: AsyncSession, *_: Any) -> None:
  await session.execute(text("SELECT no_such_column FROM invoices"))


class TestRatios:
  def test_the_gross_margin_takes_off_the_cost_of_goods(self) -> None:
    assert kpi.calculate_gross_margin(statement(200_000, k4010=80_000, k5010=20_000)) == 60

  def test_no_gross_margin_without_revenue(self) -> None:
    assert kpi.calculate_gross_margin(statement(0)) is None

  def test_the_whole_revenue_is_margin_without_class_4(self) -> None:
    assert kpi.calculate_gross_margin(statement(50_000, k5010=10_000)) == 100

  def test_the_expense_ratio(self) -> None:
    assert kpi.calculate_expense_ratio(statement(200_000, 120_000)) == 60

  def test_no_expense_ratio_without_revenue(self) -> None:
    assert kpi.calculate_expense_ratio(statement(0, 5_000)) is None


class TestCashPosition:
  def test_sums_the_19xx_accounts(self) -> None:
    assert kpi.calculate_cash_position(balances(k1930=50_000, k1931=10_000, k1510=25_000)) == 60_000

  def test_is_nothing_without_rows(self) -> None:
    assert kpi.calculate_cash_position([]) == 0

  def test_is_negative_on_a_credit_balance(self) -> None:
    assert kpi.calculate_cash_position(balances(k1930=-5_000)) == -5_000

  def test_reads_the_account_override_instead(self) -> None:
    assert kpi.calculate_cash_position(balances(k1930=50_000, k1940=10_000, k1680=700), ["1930", "1680"]) == 50_700

  def test_an_empty_override_is_none(self) -> None:
    assert kpi.calculate_cash_position(balances(k1930=50_000), []) == 50_000


class TestReceivablesAsOf:
  def test_a_range_that_has_passed_is_measured_at_its_end(self) -> None:
    assert kpi.kpi_receivables_as_of("2025-12-31", "2026-09-26") == "2025-12-31"

  @pytest.mark.parametrize("range_end", ["2026-09-26", "2026-12-31"])
  def test_a_range_ending_today_or_later_reads_the_live_state(self, range_end: str) -> None:
    assert kpi.kpi_receivables_as_of(range_end, "2026-09-26") is None


class TestVatLiability:
  @pytest.mark.parametrize(
    ("accounts", "expected"),
    [
      ({"k2611": -25_000, "k2641": 10_000}, 15_000),
      ({"k2611": -25_000, "k2621": -1_200, "k2631": -600, "k2641": 10_000}, 16_800),
      ({"k2614": -2_500, "k2645": 2_500}, 0),
      ({"k2614": -1_200, "k2647": 1_200}, 0),
      ({"k2615": -800, "k2645": 800}, 0),
      ({"k2611": -5_000, "k2641": 2_000, "k2614": -1_000, "k2645": 1_000}, 3_000),
      ({"k2611": -1_000, "k2641": 4_000}, -3_000),
      ({"k2650": -9_000, "k1930": 9_000}, 0),
      ({"k2611": (500, 5_000)}, 4_500),
    ],
    ids=[
      "output less input",
      "the reduced rates count",
      "EU reverse charge nets to zero (#715)",
      "domestic reverse charge nets to zero",
      "import moms nets to zero",
      "reverse charge beside ordinary sales",
      "a receivable is negative",
      "2650 and accounts outside the declaration stay out",
      "a debit on an output account (a correction)",
    ],
  )
  def test_the_moms_on_the_declarations_accounts(self, accounts: dict[str, Any], expected: int) -> None:
    assert kpi.calculate_vat_liability(balances(**accounts)) == expected

  def test_an_override_decides_the_accounts(self) -> None:
    assert kpi.calculate_vat_liability(balances(k2611=-5_000, k2614=-1_000, k2641=2_000), ["2611", "2641"]) == 3_000


class TestVatAccountLists:
  """Derived from ACCOUNT_RUTA: a change there changes the widget's meaning, so update these deliberately."""

  def test_the_output_accounts_cover_rutor_10_to_12_30_to_32_and_60_to_62(self) -> None:
    assert sorted(VAT_OUTPUT_ACCOUNTS) == [str(number) for rate in (2610, 2620, 2630) for number in range(rate, rate + 7)]

  def test_the_input_accounts_cover_ruta_48(self) -> None:
    assert sorted(VAT_INPUT_ACCOUNTS) == ["2640", "2641", "2642", "2645", "2646", "2647", "2649"]

  def test_the_264x_prefix_tells_them_apart(self) -> None:
    assert all(account.startswith("26") and not account.startswith("264") for account in VAT_OUTPUT_ACCOUNTS)
    assert all(account.startswith("264") for account in VAT_INPUT_ACCOUNTS)


@pytest.mark.asyncio
class TestPaymentDays:
  async def test_counts_the_payments_that_landed_in_the_range_its_last_day_included(self, books: Books) -> None:
    customer = await books.customer()
    payments = [
      ("2025-12-01", "2025-12-31T10:00:00+00:00", "paid"),  # 30 days, on the last day
      ("2024-12-01", "2025-01-01T00:00:00+00:00", "paid"),  # 31 days, on the first instant
      ("2025-12-01", "2026-01-01T00:00:00+00:00", "paid"),  # after the range
      ("2025-03-10", "2025-03-05T12:00:00+00:00", "paid"),  # paid before the invoice date: 0 days
      ("2025-02-01", "2025-02-11T00:00:00+00:00", "sent"),
    ]
    for number, (invoice_date, paid_at, status) in enumerate(payments):
      await books.invoice(customer, f"F{number}", 100, invoice_date=invoice_date, paid_at=paid_at, status=status)
    assert await kpi.fetch_payment_days_in_range(books.session, books.company_id, "2025-01-01", "2025-12-31") == {"invoiceCount": 3, "totalDays": 61}

  async def test_a_failed_read_raises(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
      reskontra_reads, "_PAID_INVOICE_DAYS", text("SELECT no_such_column FROM invoices WHERE id = :company_id AND issued IN (:from_date, :paid_before)")
    )
    with pytest.raises(DatabaseError, match="get_paid_invoice_days failed: .*no_such_column"):
      await kpi.fetch_payment_days_in_range(books.session, books.company_id, "2025-01-01", "2025-12-31")


class TestAveragePaymentDays:
  def test_is_rounded_from_five_invoices(self) -> None:
    assert kpi.average_payment_days({"invoiceCount": 5, "totalDays": 100}) == 20
    assert kpi.average_payment_days({"invoiceCount": 6, "totalDays": 101}) == 17

  def test_is_nothing_below_five(self) -> None:
    assert kpi.average_payment_days({"invoiceCount": 4, "totalDays": 100}) is None
    assert kpi.average_payment_days({"invoiceCount": 0, "totalDays": 0}) is None


@pytest.mark.asyncio
class TestTopSupplierInvoices:
  @staticmethod
  async def supplier_invoices(books: Books, supplier_id: str, count: int = 1, **columns: Any) -> None:
    """`count` like invoices of 1 kr from 2026-03-01, copies of one row."""
    first = (await books.session.execute(text("SELECT coalesce(max(arrival_number), 0) + 1 FROM supplier_invoices"))).scalar_one()
    row = {
      "supplier_id": supplier_id,
      "arrival_number": first,
      "supplier_invoice_number": f"L{first}",
      "invoice_date": "2026-03-01",
      "due_date": "2026-03-31",
      "status": "approved",
      "currency": "SEK",
      "subtotal": 1,
      "vat_amount": 0,
      "total": 1,
      "remaining_amount": 1,
      **columns,
    }
    made = await books.insert("supplier_invoices", **row)
    copied = ", ".join(name for name in ("company_id", "user_id", *row) if name not in ("arrival_number", "supplier_invoice_number"))
    await books.session.execute(text("SET LOCAL session_replication_role = replica"))
    await books.session.execute(
      text(f"""
        INSERT INTO supplier_invoices (id, arrival_number, supplier_invoice_number, {copied})
        SELECT gen_random_uuid(), arrival_number + n, 'L' || (arrival_number + n), {copied}
        FROM supplier_invoices, generate_series(1, :more) n WHERE id = CAST(:made AS uuid)
      """),
      {"more": count - 1, "made": made},
    )
    await books.session.execute(text("SET LOCAL session_replication_role = origin"))

  @staticmethod
  async def read(books: Books) -> dict[str, Any]:
    return await kpi.fetch_top_supplier_invoices(books.session, books.company_id, "2026-01-01", "2026-12-31")

  async def test_reads_every_invoice_of_the_period_but_the_credited(self, books: Books) -> None:
    supplier = await books.insert("suppliers", name="Leverantören AB", supplier_type="swedish_business")
    await self.supplier_invoices(books, supplier, 1003)
    await self.supplier_invoices(books, supplier, status="credited")
    await self.supplier_invoices(books, supplier, invoice_date="2025-12-31")
    answer = await self.read(books)
    assert (answer["error"], len(answer["data"])) == (None, 1003)
    assert answer["data"][0] == {
      "supplier_id": supplier,
      "total": 1,
      "total_sek": None,
      "currency": "SEK",
      "exchange_rate": None,
      "supplier": {"id": supplier, "name": "Leverantören AB"},
    }

  async def test_a_supplier_it_cannot_see_is_no_supplier(self, books: Books) -> None:
    await self.supplier_invoices(books, "50000000-0000-4000-8000-000000000001")
    [row] = (await self.read(books))["data"]
    assert row["supplier"] is None

  async def test_a_failed_read_is_a_value_and_leaves_the_transaction_usable(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kpi, "get_kpi_supplier_invoices", failing_read)
    answer = await self.read(books)
    assert answer["data"] is None
    assert "no_such_column" in answer["error"]["message"]
    assert (await books.session.execute(text("SELECT 1"))).scalar_one() == 1


class TestPreferences:
  def test_the_monthly_table_shows_by_default(self) -> None:
    assert get_default_preferences()["showMonthlyTable"] is True

  def test_the_monthly_table_is_no_kpi(self) -> None:
    """A definition id would be hidden by every stored kpiOrder (#2196)."""
    assert "showMonthlyTable" not in {d.id for d in KPI_DEFINITIONS}
    assert "showMonthlyTable" not in get_default_preferences()["kpiOrder"]

  def test_a_row_stored_before_the_flag_shows_it(self) -> None:
    stored = {"visibleKpis": ["netResult"], "kpiOrder": ["netResult"], "accountOverrides": {}}
    assert merge_with_defaults(stored) == {**stored, "showMonthlyTable": True}

  def test_a_stored_false_is_kept(self) -> None:
    assert merge_with_defaults({"showMonthlyTable": False})["showMonthlyTable"] is False

  def test_a_dimension_filter_shows_only_the_result_figures(self) -> None:
    """kpi_report narrows the income statement, the months and the expense accounts; the rest stay company-wide."""
    assert sorted(d.id for d in KPI_DEFINITIONS if d.follows_dimension_filter) == ["expenseRatio", "grossMargin", "netResult"]
    prefs = {
      "visibleKpis": ["netResult", "cashPosition", "outstandingReceivables", "vatLiability", "grossMargin", "avgPaymentDays"],
      "kpiOrder": ["vatLiability", "grossMargin", "netResult", "cashPosition", "outstandingReceivables", "avgPaymentDays", "expenseRatio"],
      "accountOverrides": {"cashPosition": ["1930"]},
      "showMonthlyTable": True,
    }
    assert dimension_scoped_preferences(prefs) == {**prefs, "visibleKpis": ["netResult", "grossMargin"]}
    assert len(prefs["visibleKpis"]) == 6  # type: ignore[arg-type]
