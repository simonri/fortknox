"""Parity of purchasing.api.10 with Accounted (recorded by docs/port/tools/parity/record_purchasing_api10.py): what
registering an already booked supplier invoice reads out of its verifikat, the plan with every refusal and warning it
words, and the issues of the tool's arguments (lib/supplier-invoices/register-booked.ts). The recorded texts name
Accounted where Fortknox's name Fortknox."""

import asyncio
from decimal import Decimal
from typing import Any, cast

import pytest
from api.accounts.ops import DbResult
from api.common.zod import parse, safe_parse, zod_output
from api.supplier_invoices import register_booked
from api.supplier_invoices.register_booked import (
  BookedSupplierInvoicePlan,
  BookedSupplierInvoiceRefusal,
  BookedSupplierInvoiceRow,
  RegisterBookedSupplierInvoiceInputSchema,
  RegisterBookedSupplierInvoiceParamsSchema,
  UnsupportedSupplierVoucher,
  payable_dimensions,
  payable_foreign_currency,
  payable_net_credit,
  plan_booked_supplier_invoice_registration,
  supplier_invoice_rows_from_voucher,
)


def _rows(rows: list[BookedSupplierInvoiceRow]) -> list[dict[str, Any]]:
  return [{"account_number": r.account_number, "dimensions": r.dimensions, "amount": r.amount, "description": r.description} for r in rows]


def _numbers(value: Any) -> Any:
  """A refusal's details are JSON numbers."""
  return {k: Decimal(repr(v)) if isinstance(v, float) else v for k, v in value.items()}


def _doubles(value: Any) -> Any:
  """The recorded arguments as a request's JSON: the amounts as numbers, not Decimals."""
  return {k: float(v) if isinstance(v, Decimal) else v for k, v in value.items()}


def _branded(value: Any) -> Any:
  if isinstance(value, str):
    return value.replace("Fortknox", "Accounted")
  if isinstance(value, list):
    return [_branded(v) for v in value]
  if isinstance(value, dict):
    return {k: _branded(v) for k, v in value.items()}
  return value


def test_what_a_verifikat_gives_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  def voucher_shape(lines: Any) -> dict[str, Any]:
    shape = supplier_invoice_rows_from_voucher(lines)
    refused = isinstance(shape, UnsupportedSupplierVoucher)
    return {
      "net": payable_net_credit(lines),
      "currency": payable_foreign_currency(lines),
      "shape": {"ok": False, "reason": shape.reason, "account": shape.account}
      if refused
      else {"ok": True, "rows": _rows(shape.rows), "subtotal": shape.subtotal, "vatAmount": shape.vat_amount},
      "dimensions": None if refused else payable_dimensions(lines, shape.rows),
    }

  assert_parity(voucher_shape, parity_fixture("purchasing/register_booked_voucher_shape.expected.json.gz"), signed_zero=False)


def _plan_as_ts(result: BookedSupplierInvoicePlan | BookedSupplierInvoiceRefusal) -> dict[str, Any]:
  if isinstance(result, BookedSupplierInvoiceRefusal):
    details = {"details": _numbers(result.details)} if result.details else {}
    return _branded({"ok": False, "code": result.code, "message": result.message, **details})
  voucher = result.voucher
  return _branded(
    {
      "ok": True,
      "plan": {
        "supplierName": result.supplier_name,
        "supplierInvoiceNumber": result.supplier_invoice_number,
        "paymentReference": result.payment_reference,
        "voucher": {"journalEntryId": voucher.journal_entry_id, "label": voucher.label, "entryDate": voucher.entry_date, "description": voucher.description},
        "arrivalNumber": result.arrival_number,
        "status": result.status,
        "total": result.total,
        "subtotal": result.subtotal,
        "vatAmount": result.vat_amount,
        "vatTreatment": result.vat_treatment,
        "rows": _rows(result.rows),
        "defaultDimensions": result.default_dimensions,
        "voucherLines": result.voucher_lines,
        "paidAmount": result.paid_amount,
        "remainingAmount": result.remaining_amount,
        "paidAsOf": result.paid_as_of,
        "warnings": result.warnings,
      },
    }
  )


def test_the_plan_matches_ts(parity_fixture: Any, assert_parity: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  def plan(books: Any, given: Any) -> dict[str, Any]:
    async def attempt(_session: Any, sql: str, _params: Any = None) -> DbResult:
      """The case's rows for the read this statement is, in the TS client's place."""
      answers = (
        ("FROM company_settings", [books["settings"]]),
        ("FROM suppliers", [books["supplier"]]),
        ("supplier_invoice_number = :number", books["number"]),
        ("payment_reference = :number", books["reference"]),
        ("arrival_number = :arrival", books["arrival"]),
        ("registration_journal_entry_id = CAST", books["holder"]),
        ("FROM journal_entry_lines", [{"line_description": None, "currency": None, "dimensions": None, **line} for line in books["lines"]]),
        ("FROM journal_entries", [books["voucher"]]),
      )
      return DbResult(rows=[dict(row) for row in next(rows for needle, rows in answers if needle in sql) if row is not None])

    monkeypatch.setattr(register_booked, "attempt", attempt)
    params = parse(RegisterBookedSupplierInvoiceParamsSchema, _doubles(given))
    return _plan_as_ts(asyncio.run(plan_booked_supplier_invoice_registration(cast(Any, None), "c-1", params)))

  assert_parity(plan, parity_fixture("purchasing/register_booked_plan.expected.json.gz"), signed_zero=False)


def test_the_arguments_issues_match_ts(parity_fixture: Any, assert_parity: Any) -> None:
  def input_issues(value: Any) -> Any:
    parsed = safe_parse(RegisterBookedSupplierInvoiceInputSchema, _doubles(value))
    if parsed.error is not None:
      return [{"code": issue.code, "path": issue.path, "message": issue.message} for issue in parsed.error.issues]
    return zod_output(parsed.data)

  assert_parity(input_issues, parity_fixture("purchasing/register_booked_input.expected.json.gz"))
