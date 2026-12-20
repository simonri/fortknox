"""The server's port of src/lib/inkorg/decision.ts: nothingRead's cases of src/lib/inkorg/__tests__/decision.test.ts
(the rest of the 73 run against the web port, apps/web/src/lib/inkorg/decision.test.ts), and ALL_STARTABLE."""

from typing import Any

from api.documents.inkorg_decision import ALL_STARTABLE, nothing_read


def reading(**over: Any) -> dict[str, Any]:
  """The fixtures' reading(): a reading with only what a test sets, everything else empty."""
  return {
    "supplier": {
      "name": None,
      "orgNumber": None,
      "vatNumber": None,
      "address": None,
      "bankgiro": None,
      "plusgiro": None,
      "iban": None,
      "bic": None,
      **over.get("supplier", {}),
    },
    "invoice": {"invoiceNumber": None, "invoiceDate": None, "dueDate": None, "paymentReference": None, "currency": "SEK", **over.get("invoice", {})},
    "lineItems": [],
    "totals": {"subtotal": None, "vatAmount": None, "total": None, **over.get("totals", {})},
    "vatBreakdown": [],
    "confidence": 0.9,
    "documentKind": over.get("documentKind"),
    "payment": over.get("payment"),
    "prominentAmounts": over.get("prominentAmounts"),
  }


class TestNothingRead:
  def test_is_true_for_no_reading_and_for_the_empty_skeleton_false_once_one_value_was_read(self) -> None:
    assert nothing_read(None) is True
    assert nothing_read(reading()) is True
    assert nothing_read(reading(supplier={"name": "ICA"})) is False
    assert nothing_read(reading(invoice={"invoiceDate": "2026-10-01"})) is False
    assert nothing_read(reading(prominentAmounts=[{"amount": 0}])) is True
    assert nothing_read(reading(prominentAmounts=[{"amount": 45}])) is False

  def test_counts_the_empty_reading_only_the_default_currency_as_nothing_read(self) -> None:
    assert nothing_read(reading()) is True

  def test_anything_read_counts(self) -> None:
    assert nothing_read(reading(totals={"total": 99})) is False
    assert nothing_read(reading(totals={"subtotal": 0})) is False
    assert nothing_read({**reading(), "lineItems": [{"description": "Kaffe"}]}) is False
    assert nothing_read({**reading(), "vatBreakdown": [{"rate": 25}]}) is False
    assert nothing_read(reading(supplier={"name": ""})) is True


class TestAllStartable:
  def test_is_every_package_on(self) -> None:
    assert ALL_STARTABLE == {"supplier_invoices": True, "expenses": True, "sole_trader": False, "cash_method": False}
