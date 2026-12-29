"""Port of src/extensions/general/arcim-migration/lib/__tests__/invoice-scope.test.ts: which provider invoices a migration
run fetches in detail (#2469)."""

from datetime import date
from typing import Any

import pytest
from api.migration_providers.invoice_scope import MigrationJobScope, fiscal_year_scope_from_imports, invoice_scope_now, invoice_within_scope

SCOPE = {"start": "2026-01-01", "end": "2026-12-31"}


def dto(issued: Any, paid: bool, settled: str | None = None) -> dict[str, Any]:
  return {"issueDate": issued, "paymentStatus": {"paid": paid, "balance": {"value": 0 if paid else 100, "currencyCode": "SEK"}, "lastPaymentDate": settled}}


class TestInvoiceWithinScope:
  @pytest.mark.parametrize(
    ("invoice", "kept"),
    [
      pytest.param(dto("2026-03-14", True), True, id="paid, issued inside"),
      pytest.param(dto("2025-11-30", True), False, id="paid, issued before"),
      pytest.param(dto("2027-01-02", True), False, id="paid, issued after"),
      pytest.param(dto("2024-06-01", False), True, id="unpaid from any earlier year"),
      pytest.param(dto("2026-12-31", False), True, id="unpaid on the last day"),
      pytest.param(dto("2027-01-01", False), False, id="unpaid, issued after: its year was not imported (crm#1660)"),
      pytest.param(dto("2027-06-03", False), False, id="unpaid, issued long after"),
      pytest.param(dto("2027-01-02", True, "2027-01-20"), False, id="paid, issued after, payment date known"),
      pytest.param(dto("2025-12-20", True, "2026-01-15"), True, id="prior year settled inside: backs the opening balance"),
      pytest.param(dto("2025-12-20", True, "2026-01-01"), True, id="prior year settled on the first day"),
      pytest.param(dto("2025-12-20", True, "2027-02-01"), True, id="prior year settled after the scope"),
      pytest.param(dto("2025-06-20", True, "2025-07-15"), False, id="prior year settled before the scope"),
      pytest.param(dto("2025-12-20", True), False, id="no payment date: the issue date decides"),
      pytest.param(dto("2025-12-20", True, "okänt"), False, id="unreadable payment date"),
      pytest.param(dto("2026-01-01", True), True, id="the first day"),
      pytest.param(dto("2026-12-31", True), True, id="the last day"),
      pytest.param(dto("2025-12-31T23:00:00Z", True), False, id="a timestamp reads by its date part"),
      pytest.param(dto("", True), True, id="unreadable issue date is kept"),
      pytest.param(dto(None, True), True, id="no issue date is kept"),
      pytest.param(dto("14/03/2025", True), True, id="another date format is kept"),
      pytest.param(dto("2025-13-01", True), True, id="month 13 is unreadable"),
      pytest.param(dto("2025-02-30", True), True, id="30 February is unreadable"),
      pytest.param(dto("2025-02-28", True), False, id="a real day before the scope still declines"),
    ],
  )
  def test_judges_an_invoice(self, invoice: dict[str, Any], kept: bool) -> None:
    assert invoice_within_scope(invoice, SCOPE) is kept

  def test_reads_a_job_scope_by_its_years_alone_and_filters_nothing_when_it_has_none(self) -> None:
    assert not invoice_within_scope(dto("2019-06-01", True), {**SCOPE, "allSupplierInvoices": True})
    assert invoice_within_scope(dto("2019-06-01", True), {"allSupplierInvoices": True})
    assert invoice_within_scope(dto("2019-01-01", True), None)


class TestFiscalYearScopeFromImports:
  def test_spans_the_earliest_start_to_the_latest_end(self) -> None:
    rows = [
      {"fiscal_year_start": date(2026, 1, 1), "fiscal_year_end": date(2026, 12, 31)},
      {"fiscal_year_start": "2025-01-01", "fiscal_year_end": "2025-12-31"},
    ]
    assert fiscal_year_scope_from_imports(rows) == {"start": "2025-01-01", "end": "2026-12-31"}

  def test_is_none_without_imports_so_nothing_is_filtered(self) -> None:
    assert fiscal_year_scope_from_imports([]) is None
    assert fiscal_year_scope_from_imports(None) is None

  def test_is_none_when_an_import_lacks_its_bounds_rather_than_guessing(self) -> None:
    rows = [{"fiscal_year_start": "2026-01-01", "fiscal_year_end": "2026-12-31"}, {"fiscal_year_start": None, "fiscal_year_end": None}]
    assert fiscal_year_scope_from_imports(rows) is None


class TestInvoiceScopeNow:
  """crm#2002: the years a job was created with are a snapshot."""

  CREATED: MigrationJobScope = {"start": "2017-05-01", "end": "2023-04-30"}
  NOW: Any = {"start": "2017-05-01", "end": "2027-04-30"}

  def test_judges_by_the_years_imported_now_not_those_the_job_was_created_with(self) -> None:
    scope = invoice_scope_now(self.CREATED, self.NOW)
    assert scope == self.NOW
    assert not invoice_within_scope(dto("2025-09-14", True), self.CREATED)
    assert invoice_within_scope(dto("2025-09-14", True), scope)
    assert invoice_within_scope(dto("2026-11-07", False), scope)

  def test_narrows_too(self) -> None:
    assert invoice_scope_now(self.NOW, self.CREATED) == self.CREATED  # type: ignore[arg-type]

  def test_keeps_the_members_request_for_paid_supplier_invoices(self) -> None:
    assert invoice_scope_now({**self.CREATED, "allSupplierInvoices": True}, self.NOW) == {**self.NOW, "allSupplierInvoices": True}

  def test_the_stored_years_stand_in_only_when_no_import_has_bounds(self) -> None:
    assert invoice_scope_now(self.CREATED, None) == self.CREATED
    assert invoice_scope_now(None, None) is None
    assert invoice_scope_now(None, self.NOW) == self.NOW
