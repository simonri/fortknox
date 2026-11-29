"""invoicing.api.14 against Node (fixtures from docs/port/tools/parity/record_invoicing_api14.py): the kundorder line
math (lines.ts), the quantity arithmetic (progress.ts), the invoice pick and leveransdatum
(create-invoice-from-order.ts), the voucher-matching-shared.ts helpers and the customer voucher scorer
(voucher-matching.ts findMatchingVouchersForInvoice over in-memory rows).

The TS computed in doubles, so the recorded inputs reach the sales-order ports as floats (the JS numbers) and the
ports' float results are compared as the JS numbers they print. The scorer's rows reach the port as Decimal, as the
numeric columns the SQL read returns them."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.ledger_line_amount import document_currency
from api.invoices.voucher_matching import (
  AMOUNT_TOLERANCE,
  candidate_amount_band,
  compute_remaining,
  group_matched_entries,
  is_date_within_days,
  locked_period_ids,
  rank_voucher_candidates,
  round2,
)
from api.money import from_double
from api.sales_orders.create_invoice import PickedLine, delivery_date_for, pick_lines
from api.sales_orders.lines import normalize_sales_order_lines
from api.sales_orders.progress import delivery_progress, invoicing_progress, qty_greater, round_qty, with_invoiced_quantities
from api.tests.invoicing.conftest import install as install_owner_fakes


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


def test_round2(parity_fixture, assert_parity) -> None:
  assert_parity(lambda n: _wire(round2(float(n))), parity_fixture("invoicing/voucher_round2.expected.json.gz"))


def test_is_date_within_days(parity_fixture, assert_parity) -> None:
  assert_parity(is_date_within_days, parity_fixture("invoicing/voucher_date_within_days.expected.json.gz"))


def test_find_matching_vouchers_for_invoice(parity_fixture, assert_parity) -> None:
  """findMatchingVouchersForInvoice's ranked candidates (confidence, reason, order, locked flag, matched amount) over
  the seeded rows the fake client served; each read's answer goes where find_matching_vouchers_for_invoice puts its
  query result."""

  def run(setup: dict[str, Any]) -> list[dict[str, Any]]:
    invoice = setup["invoice"]
    remaining = compute_remaining(invoice)
    if remaining <= AMOUNT_TOLERANCE:
      return []
    entries = setup["entries"]
    lines_by_entry = {str(e["id"]): e["journal_entry_lines"] for e in entries}
    by_entry = group_matched_entries(entries, lines_by_entry, document_currency(invoice.get("currency")), is_cash=setup["accounting_method"] == "cash")
    if not by_entry:
      return []
    period_ids = list(dict.fromkeys(str(v[0]["fiscal_period_id"]) for v in by_entry.values()))
    for entry_id in setup["links"]:
      by_entry.pop(entry_id, None)
    if not by_entry:
      return []
    locked = set(period_ids) if setup["periods"] is None else locked_period_ids(setup["periods"])
    return _wire(rank_voucher_candidates(by_entry, invoice, remaining, locked, int(setup.get("limit", 10))))

  assert_parity(run, parity_fixture("invoicing/voucher_matches.expected.json.gz"))
