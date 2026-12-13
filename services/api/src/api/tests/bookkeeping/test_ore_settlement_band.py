"""lib/bookkeeping/__tests__/ore-settlement-band.test.ts (new at f55bc8614): öresavrundning at every door that books
or plans it. Pure SEK, a gap strictly under one krona, on 3740. Each pair sits on a side of the edge; the SQL door is
held to the same table by tests/integrity (ore-settlement-residual-parity).

The picker door (planPickedAllocations, lib/transactions/split-match.ts) is browser-only in Fortknox: its cases are
apps/web/src/lib/transactions/ore-settlement-band-picker.test.ts. batchAllocationSettledAmount
(sql-posting-business-events.ts, bookkeeping.api.15) has no port yet: its cases wait on the stub.
"""

from typing import Any

import pytest
from api.bookkeeping.invoice_payment_lines import build_invoice_payment_clearing_lines
from api.bookkeeping.ore_rounding import ore_settlement_residual
from api.bookkeeping.sql_posting_business_events import batch_allocation_settled_amount
from api.invoices.apply_invoice_payment import plan_invoice_payment
from api.invoices.apply_supplier_payment import plan_supplier_payment
from api.invoices.batch_allocation_preview import build_batch_allocation_preview
from api.money import to_double
from api.tests.port_manifest import behind_pin

BATCH_PREVIEW_HEAD = behind_pin("files", "src/lib/invoices/batch-allocation-preview.ts", "the row currency is optional at head")
BATCH_SETTLED_AMOUNT = "api.bookkeeping.sql_posting_business_events.batch_allocation_settled_amount"

INSIDE = [(100, 99.01), (100, 100.99), (100, 100.5), (533.75, 534)]
OUTSIDE = [(100, 99), (100, 98.99)]


def facts(owed: float, amount: float) -> dict[str, Any]:
  return {
    "kind": "customer_invoice",
    "invoiceId": "i",
    "partyId": "p",
    "amount": amount,
    "invoice": {"currency": "SEK", "remaining_amount": owed, "total": owed},
  }


def preview_rows(owed: float, bank: float) -> list[dict[str, Any]]:
  return build_batch_allocation_preview(
    {
      "transaction": {"amount": bank, "date": "2026-06-05"},
      "bankAccount": "1930",
      "allocations": [{"kind": "customer_invoice", "invoice_id": "i", "amount": bank}],
      "invoices": {"i": {"currency": "SEK", "remaining_amount": owed, "total": owed}},
    }
  )["lines"]


def plan_shape(answer: dict[str, Any]) -> tuple[Any, Any, Any]:
  return answer["ok"], answer["plan"]["oreSettled"], answer["plan"]["newStatus"]


def settled_amount(fact: dict[str, Any], currency: str) -> float:
  """The settled amount as the TS number it is, whether the port answers a Decimal or a float."""
  return to_double(batch_allocation_settled_amount(fact, currency))


class TestInsideTheBand:
  """Inside the band the invoice settles and 3740 carries the gap."""

  @pytest.mark.parametrize(("owed", "bank"), INSIDE)
  def test_the_definition(self, owed: float, bank: float) -> None:
    assert ore_settlement_residual(owed, bank) != 0

  @BATCH_PREVIEW_HEAD
  @pytest.mark.parametrize(("owed", "bank"), INSIDE)
  def test_the_batch_preview(self, owed: float, bank: float) -> None:
    assert any(line["account_number"] == "3740" for line in preview_rows(owed, bank))

  @pytest.mark.needs_stub(BATCH_SETTLED_AMOUNT)
  @pytest.mark.parametrize(("owed", "bank"), INSIDE)
  def test_the_batch_payment_event(self, owed: float, bank: float) -> None:
    assert settled_amount(facts(owed, bank), "SEK") == owed

  @pytest.mark.parametrize(("owed", "bank"), INSIDE)
  def test_both_payment_plans(self, owed: float, bank: float) -> None:
    invoice = {"total": owed, "remaining_amount": owed}
    assert plan_shape(plan_invoice_payment(invoice, bank, {"absorbOreRounding": True})) == (True, True, "paid")
    assert plan_shape(plan_supplier_payment(invoice, bank, {"absorbOreRounding": True})) == (True, True, "paid")

  @pytest.mark.parametrize(("owed", "bank"), INSIDE)
  def test_the_bank_match_clearing_lines(self, owed: float, bank: float) -> None:
    cleared = build_invoice_payment_clearing_lines(
      {"amount": bank, "amount_sek": None, "currency": "SEK", "exchange_rate": None},
      {"currency": "SEK", "exchange_rate": None, "remaining_amount": owed, "total": owed, "paid_amount": 0},
      "x",
      None,
      "1930",
    )
    assert cleared["oreRoundingSek"] != 0


class TestOutsideTheBand:
  """A krona or more short is no öresavrundning."""

  @pytest.mark.parametrize(("owed", "bank"), OUTSIDE)
  def test_the_definition(self, owed: float, bank: float) -> None:
    assert ore_settlement_residual(owed, bank) == 0

  @BATCH_PREVIEW_HEAD
  @pytest.mark.parametrize(("owed", "bank"), OUTSIDE)
  def test_the_batch_preview(self, owed: float, bank: float) -> None:
    assert not any(line["account_number"] == "3740" for line in preview_rows(owed, bank))

  @pytest.mark.needs_stub(BATCH_SETTLED_AMOUNT)
  @pytest.mark.parametrize(("owed", "bank"), OUTSIDE)
  def test_the_batch_payment_event(self, owed: float, bank: float) -> None:
    assert settled_amount(facts(owed, bank), "SEK") == bank

  @pytest.mark.parametrize(("owed", "bank"), OUTSIDE)
  def test_both_payment_plans(self, owed: float, bank: float) -> None:
    invoice = {"total": owed, "remaining_amount": owed}
    assert plan_shape(plan_invoice_payment(invoice, bank, {"absorbOreRounding": True})) == (True, False, "partially_paid")
    assert plan_shape(plan_supplier_payment(invoice, bank, {"absorbOreRounding": True})) == (True, False, "partially_paid")


class TestAForeignInvoiceNeverRoundsOn3740:
  @BATCH_PREVIEW_HEAD
  def test_the_batch_preview_books_the_gap_as_a_kursdifferens(self) -> None:
    lines = build_batch_allocation_preview(
      {
        "transaction": {"amount": 1130.5, "date": "2026-06-05"},
        "bankAccount": "1930",
        "allocations": [{"kind": "customer_invoice", "invoice_id": "i", "amount": 1130.5}],
        "invoices": {"i": {"currency": "EUR", "exchange_rate": 11.3, "remaining_amount": 100, "total": 100}},
      }
    )["lines"]
    assert not any(line["account_number"] == "3740" for line in lines)
    assert any(line["account_number"] == "3960" for line in lines)

  @pytest.mark.needs_stub(BATCH_SETTLED_AMOUNT)
  def test_the_batch_payment_event_settles_the_whole_remainder_in_its_currency(self) -> None:
    fact = {**facts(100, 1130.5), "invoice": {"currency": "EUR", "remaining_amount": 100, "total": 100}}
    assert settled_amount(fact, "SEK") == 100
