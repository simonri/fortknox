"""invoicing.api.14 against Node (fixtures from docs/port/tools/parity/record_invoicing_api14.py): the kundorder line
math (lines.ts), the quantity arithmetic (progress.ts), the invoice pick and leveransdatum
(create-invoice-from-order.ts), the voucher-matching-shared.ts helpers and the customer voucher scorer
(voucher-matching.ts findMatchingVouchersForInvoice over in-memory rows).

The TS computed in doubles, so the recorded inputs reach the sales-order ports as floats (the JS numbers) and the
ports' float results are compared as the JS numbers they print."""

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from api.invoices import invoice_settlement_side, voucher_matching, voucher_matching_shared
from api.invoices.voucher_label import VoucherNumber
from api.invoices.voucher_matching import find_matching_vouchers_for_invoice
from api.invoices.voucher_matching_shared import candidate_amount_band, is_date_within_days
from api.money import from_double
from api.sales_orders.create_invoice import PickedLine, delivery_date_for, pick_lines
from api.sales_orders.lines import normalize_sales_order_lines
from api.sales_orders.progress import delivery_progress, invoicing_progress, qty_greater, round_qty, with_invoiced_quantities
from api.tests.invoicing.conftest import install as install_owner_fakes
from sqlalchemy.exc import DBAPIError


def _doubles(value: Any) -> Any:
  """The recorded inputs as the JS numbers the TS held."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, int) and not isinstance(value, bool):
    return float(value)
  if isinstance(value, Mapping):
    return {k: _doubles(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_doubles(v) for v in value]
  return value


def _wire(value: Any) -> Any:
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, Mapping):
    return {k: _wire(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [_wire(v) for v in value]
  return value


def _failure(code: str | None, details: Any) -> dict[str, Any]:
  return {"ok": False, "code": code} if details is None else {"ok": False, "code": code, "details": details}


def test_normalize_sales_order_lines(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """Line net through compute_line_net, roundOre VAT per line, the running roundOre subtotal / VAT and the total, or
  the VAT-rule refusal with the permitted rates. The vat country-code helpers are vat stubs, run as their TS behavior
  while they are."""
  install_owner_fakes(monkeypatch)

  def run(items: list[dict[str, Any]], customer: dict[str, Any]) -> dict[str, Any]:
    result = normalize_sales_order_lines(_doubles(items), customer)
    if not result.ok:
      return _wire(_failure(result.code, result.details))
    return _wire({"ok": True, "rows": result.rows, "totals": result.totals})

  assert_parity(run, parity_fixture("invoicing/sales_order_normalize_lines.expected.json.gz"))


def test_round_qty(parity_fixture, assert_parity) -> None:
  assert_parity(lambda n: _wire(round_qty(float(n))), parity_fixture("invoicing/sales_order_round_qty.expected.json.gz"))


def test_qty_greater(parity_fixture, assert_parity) -> None:
  assert_parity(lambda a, b: qty_greater(float(a), float(b)), parity_fixture("invoicing/sales_order_qty_greater.expected.json.gz"))


def test_delivery_and_invoicing_progress(parity_fixture, assert_parity) -> None:
  def run(items: list[dict[str, Any]]) -> dict[str, Any]:
    rows = _doubles(items)
    return {"delivery": delivery_progress(rows), "invoicing": invoicing_progress(rows)}

  assert_parity(run, parity_fixture("invoicing/sales_order_progress.expected.json.gz"))


def test_with_invoiced_quantities(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda items, invoiced: _wire(with_invoiced_quantities(_doubles(items), _doubles(invoiced))),
    parity_fixture("invoicing/sales_order_with_invoiced.expected.json.gz"),
  )


def test_pick_lines(parity_fixture, assert_parity) -> None:
  """The picked lines reduced to {id, quantity} and the leveransdatum deliveryDateFor gives them, or the refusal."""

  def run(order: dict[str, Any], input_: dict[str, Any]) -> dict[str, Any]:
    picked, failure = pick_lines(_doubles(order), _doubles(input_))
    if failure is not None:
      return _wire(_failure(failure.code, failure.details))
    assert picked is not None
    return _wire({"ok": True, "picked": [{"id": p.item["id"], "quantity": p.quantity} for p in picked], "deliveryDate": delivery_date_for(picked)})

  assert_parity(run, parity_fixture("invoicing/sales_order_pick_lines.expected.json.gz"))


def test_delivery_date_for(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda picked: delivery_date_for([PickedLine(p["item"], p["quantity"]) for p in _doubles(picked)]),
    parity_fixture("invoicing/sales_order_delivery_date.expected.json.gz"),
  )


def test_candidate_amount_band(parity_fixture, assert_parity) -> None:
  def run(remaining: Decimal, total: Decimal) -> dict[str, Any]:
    floor, ceil = candidate_amount_band(float(remaining), float(total))
    return _wire({"floor": floor, "ceil": ceil})

  assert_parity(run, parity_fixture("invoicing/voucher_amount_band.expected.json.gz"))


def test_is_date_within_days(parity_fixture, assert_parity) -> None:
  assert_parity(is_date_within_days, parity_fixture("invoicing/voucher_date_within_days.expected.json.gz"))


class _Rows:
  """The rows of one read, as the matcher takes them off a result."""

  def __init__(self, rows: list[dict[str, Any]]) -> None:
    self.rows = rows

  def mappings(self) -> list[dict[str, Any]]:
    return self.rows

  def scalars(self) -> list[str]:
    return [row["id"] for row in self.rows]


class _Session:
  """Answers the payment-row and period reads with the case's rows, as the TS's fake client did."""

  def __init__(self, setup: dict[str, Any]) -> None:
    self.setup = setup

  @asynccontextmanager
  async def begin_nested(self) -> AsyncIterator[None]:
    yield

  async def execute(self, statement: Any, _params: Any) -> _Rows:
    if "FROM invoice_payments" in str(statement):
      return _Rows(self.setup["uses"])
    assert "FROM fiscal_periods" in str(statement)
    if self.setup["periods"] is None:
      raise DBAPIError("SELECT", {}, Exception("periods unavailable"))
    return _Rows([p for p in self.setup["periods"] if p["is_closed"] is True or p["locked_at"] is not None])


def test_find_matching_vouchers_for_invoice(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """findMatchingVouchersForInvoice's ranked candidates (confidence, reason, order, locked flag, matched amount, share
  fields) over the seeded rows the fake client served."""
  case: dict[str, Any] = {}

  async def side(*_args: Any) -> Any:
    return invoice_settlement_side.invoice_settlement_side_for(case["accounting_method"], None)

  async def settlement_lines(_session: Any, **_query: Any) -> list[dict[str, Any]]:
    lines = [{**line, "journal_entry_id": e["id"], "journal_entries": e} for e in case["entries"] for line in e["journal_entry_lines"]]
    return sorted(lines, key=lambda line: line["id"])

  async def every_line(_session: Any, entry_ids: list[str], _columns: str) -> list[dict[str, Any]]:
    return [{**line, "journal_entry_id": e["id"]} for e in case["entries"] if e["id"] in entry_ids for line in (*e["journal_entry_lines"], *e["other_lines"])]

  async def no_accounts(*_args: Any) -> list[str]:
    return []

  monkeypatch.setattr(voucher_matching, "resolve_invoice_settlement_side", side)
  monkeypatch.setattr(voucher_matching_shared, "fetch_entry_lines", settlement_lines)
  monkeypatch.setattr(invoice_settlement_side, "fetch_lines_by_entry_ids", every_line)
  monkeypatch.setattr(invoice_settlement_side, "invoice_line_posting_accounts", no_accounts)

  def run(setup: dict[str, Any]) -> list[dict[str, Any]]:
    case.clear()
    case.update(_doubles(setup))
    options: dict[str, Any] = {"limit": int(setup.get("limit", 10)), "include_shared": setup.get("include_shared", False)}
    if setup.get("named"):
      options["voucher"] = VoucherNumber(None, 1)
    return _wire(asyncio.run(find_matching_vouchers_for_invoice(_Session(case), "company-1", case["invoice"], **options)))  # type: ignore[arg-type]

  assert_parity(run, parity_fixture("invoicing/voucher_matches.expected.json.gz"))
