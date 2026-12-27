"""Parity of invoicing.api.26 with Accounted (recorded by docs/port/tools/parity/record_invoicing_api26_register_booked.py):
what registering an already booked customer invoice reads out of its verifikat, the plan with every refusal and warning it
words, and the issues of the tool's arguments (lib/invoices/register-booked-invoice.ts). The recorded texts name Accounted
where Fortknox's name Fortknox."""

import asyncio
from dataclasses import asdict
from decimal import Decimal
from typing import Any, cast

import pytest
from api.accounts.ops import DbResult
from api.common.zod import parse, safe_parse, zod_output
from api.invoices import register_booked_invoice as registration
from api.invoices.register_booked_invoice import (
  BookedInvoicePlan,
  BookedInvoiceRefusal,
  RegisterBookedInvoiceInputSchema,
  RegisterBookedInvoiceParamsSchema,
  UnderivableVoucherVat,
  derive_invoice_vat_from_voucher,
  plan_booked_invoice_registration,
  receivable_foreign_currency,
  receivable_in_currency,
  receivable_net_debit,
)
from pydantic.alias_generators import to_camel


def _as_ts(value: Any) -> Any:
  """A dataclass's fields under the TS's names, its doubles as the recorded numbers, its texts naming Accounted."""
  if isinstance(value, dict):
    return {k: _as_ts(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_as_ts(v) for v in value]
  if isinstance(value, float):
    return Decimal(repr(value))
  return value.replace("Fortknox", "Accounted") if isinstance(value, str) else value


def _fields(value: Any) -> dict[str, Any]:
  return {to_camel(k): _as_ts(v) for k, v in asdict(value).items()}


def _doubles(value: dict[str, Any]) -> dict[str, Any]:
  """The recorded arguments as a request's JSON: the amounts as numbers, not Decimals."""
  return {k: float(v) if isinstance(v, Decimal) else v for k, v in value.items()}


def test_what_a_verifikat_gives_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  def voucher_shape(lines: Any, total: Any) -> dict[str, Any]:
    in_euro = receivable_in_currency(lines, "EUR")
    vat = derive_invoice_vat_from_voucher(lines, Decimal(total))
    return {
      "net": receivable_net_debit(lines),
      "currency": receivable_foreign_currency(lines),
      "inEuro": None if in_euro is None else _fields(in_euro),
      "vat": {"ok": False, "reason": vat.reason} if isinstance(vat, UnderivableVoucherVat) else {"ok": True, "vat": _fields(vat)},
    }

  assert_parity(voucher_shape, parity_fixture("invoicing/register_booked_invoice_voucher_shape.expected.json.gz"), signed_zero=False)


def _outcome_as_ts(result: BookedInvoicePlan | BookedInvoiceRefusal) -> dict[str, Any]:
  if isinstance(result, BookedInvoiceRefusal):
    return {"ok": False, "code": result.code, "message": _as_ts(result.message), **({"details": _as_ts(result.details)} if result.details else {})}
  return {"ok": True, "plan": {**_fields(result), "voucher": _fields(result.voucher)}}


def test_the_plan_matches_ts(parity_fixture: Any, assert_parity: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  def plan(books: Any, given: Any) -> dict[str, Any]:
    async def attempt(_session: Any, sql: str, _params: Any = None) -> DbResult:
      """The case's rows for the read this statement is, in the TS client's place."""
      answers = (
        ("FROM company_settings", [books["settings"]]),
        ("FROM customers", [books["customer"]]),
        ("invoice_number = :number", books["number"]),
        ("invoice_number = :issued_spelling", books["issued"]),
        ("AND journal_entry_id = CAST", books["holder"]),
        ("FROM journal_entry_lines", [{"line_description": None, "currency": None, **line} for line in books["lines"]]),
        ("FROM journal_entries", [books["voucher"]]),
      )
      return DbResult(rows=[dict(row) for row in next(rows for needle, rows in answers if needle in sql) if row is not None])

    monkeypatch.setattr(registration, "attempt", attempt)
    params = parse(RegisterBookedInvoiceParamsSchema, _doubles(given))
    return _outcome_as_ts(asyncio.run(plan_booked_invoice_registration(cast(Any, None), "c-1", params, today="2026-03-10")))

  assert_parity(plan, parity_fixture("invoicing/register_booked_invoice_plan.expected.json.gz"), signed_zero=False)


def test_the_arguments_issues_match_ts(parity_fixture: Any, assert_parity: Any) -> None:
  def input_issues(value: Any) -> Any:
    parsed = safe_parse(RegisterBookedInvoiceInputSchema, _doubles(value))
    if parsed.error is not None:
      return [{"code": issue.code, "path": issue.path, "message": issue.message} for issue in parsed.error.issues]
    return zod_output(parsed.data)

  assert_parity(input_issues, parity_fixture("invoicing/register_booked_invoice_input.expected.json.gz"))
