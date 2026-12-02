"""Port of src/lib/api/__tests__/schemas-accrual-period.test.ts: periodisering period rules on invoice lines. Any 1-120
calendar month span, except a period lying only in the invoice month (it moves nothing). The supplier side refuses
that in the schema, where invoice_date is in the body; the customer side refuses it where every door meets.

The cases that need lib/api/schemas.ts at the pin are behind_pin until platform.delta.03 brings it there."""

from typing import Any

import pytest

from api.common.api_schemas.invoices import CreateInvoiceItemSchema
from api.common.api_schemas.purchasing import CreateSupplierInvoiceItemSchema, CreateSupplierInvoiceSchema
from api.common.zod import safe_parse
from api.tests.port_manifest import behind_pin

SCHEMAS_AT_PIN = behind_pin("files", "src/lib/api/schemas.ts", "the periodisering period and account rules on invoice lines")
SUPPLIER_ID = "11111111-1111-4111-8111-111111111111"

@pytest.fixture(autouse=True)
def _vat_owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  """vat's treatmentDeductsInputVat, which the supplier schema's refine reads, through purchasing's owner fake while
  vat is unported."""
  from api.common.api_schemas import purchasing as purchasing_schemas
  from api.tests.ledger.owner_fakes import fake_if_stubbed
  from api.tests.purchasing.purchasing_fakes import default_vat_rate_for_treatment, treatment_deducts_input_vat

  fake_if_stubbed(monkeypatch, purchasing_schemas, "treatment_deducts_input_vat", treatment_deducts_input_vat)
  fake_if_stubbed(monkeypatch, purchasing_schemas, "default_vat_rate_for_treatment", default_vat_rate_for_treatment)



def supplier_invoice(start: str, end: str, invoice_date: str = "2026-10-15") -> dict[str, Any]:
  return {
    "supplier_id": SUPPLIER_ID,
    "supplier_invoice_number": "F-1001",
    "invoice_date": invoice_date,
    "due_date": "2026-10-31",
    "items": [
      {
        "description": "Lokalhyra",
        "amount": 5000,
        "account_number": "5010",
        "vat_rate": 0.25,
        "accrual_period_start": start,
        "accrual_period_end": end,
        "accrual_balance_account": "1710",
      }
    ],
  }


def issue_messages(schema: Any, raw: Any) -> list[dict[str, str]]:
  result = safe_parse(schema, raw)
  if result.success or result.error is None:
    return []
  return [{"path": ".".join(str(p) for p in i.path), "message": i.message} for i in result.error.issues]


def ok(schema: Any, raw: Any) -> bool:
  return safe_parse(schema, raw).success


class TestCreateSupplierInvoiceSchemaPeriodiseringPeriod:
  @SCHEMAS_AT_PIN
  def test_accepts_november_only_on_an_october_invoice(self) -> None:
    assert ok(CreateSupplierInvoiceSchema, supplier_invoice("2026-11-01", "2026-11-30"))

  @SCHEMAS_AT_PIN
  def test_refuses_a_period_lying_only_in_the_invoice_month_on_the_row(self) -> None:
    raw = supplier_invoice("2026-10-01", "2026-10-31")
    assert not ok(CreateSupplierInvoiceSchema, raw)
    assert issue_messages(CreateSupplierInvoiceSchema, raw) == [
      {"path": "items.0.accrual_period_end", "message": "Perioden måste omfatta en annan månad än fakturamånaden"}
    ]

  def test_accepts_a_period_that_starts_on_the_invoice_date_and_reaches_into_the_next_month(self) -> None:
    assert ok(CreateSupplierInvoiceSchema, supplier_invoice("2026-10-15", "2026-11-14"))

  def test_still_caps_the_period_at_120_months(self) -> None:
    assert ok(CreateSupplierInvoiceSchema, supplier_invoice("2026-11-01", "2036-10-31"))
    too_long = supplier_invoice("2026-11-01", "2036-11-30")
    assert not ok(CreateSupplierInvoiceSchema, too_long)
    assert issue_messages(CreateSupplierInvoiceSchema, too_long) == [
      {"path": "items.0.accrual_period_end", "message": "Periodisering kan omfatta högst 120 månader"}
    ]


class TestInvoiceLineSchemasAOneMonthPeriodPassesTheRowRules:
  @SCHEMAS_AT_PIN
  def test_supplier_line(self) -> None:
    raw = {"description": "Lokalhyra", "amount": 5000, "account_number": "5010", "accrual_period_start": "2026-11-01", "accrual_period_end": "2026-11-30"}
    assert ok(CreateSupplierInvoiceItemSchema, raw)

  @SCHEMAS_AT_PIN
  def test_customer_line(self) -> None:
    raw = {
      "description": "Support november",
      "quantity": 1,
      "unit": "st",
      "unit_price": 5000,
      "vat_rate": 25,
      "accrual_period_start": "2026-11-01",
      "accrual_period_end": "2026-11-30",
      "accrual_balance_account": "2970",
    }
    assert ok(CreateInvoiceItemSchema, raw)

  def test_customer_line_still_refuses_more_than_120_months(self) -> None:
    raw = {
      "description": "Licens",
      "quantity": 1,
      "unit": "st",
      "unit_price": 5000,
      "vat_rate": 25,
      "accrual_period_start": "2026-11-01",
      "accrual_period_end": "2036-11-30",
    }
    assert not ok(CreateInvoiceItemSchema, raw)


class TestCreateInvoiceItemSchemaPeriodiseringAccount:
  """Upplupen intäkt (17xx, #62): the interim account on a customer line may be 29xx (förutbetald) or 17xx
  (upplupen); anything else is refused."""

  @staticmethod
  def customer_line(account: str) -> dict[str, Any]:
    return {
      "description": "Konsultation september",
      "quantity": 1,
      "unit": "st",
      "unit_price": 30000,
      "vat_rate": 25,
      "accrual_period_start": "2026-09-01",
      "accrual_period_end": "2026-09-30",
      "accrual_balance_account": account,
    }

  @SCHEMAS_AT_PIN
  def test_accepts_1790_and_1750_as_an_upplupen_intakt_and_2970_as_a_forutbetald(self) -> None:
    for account in ("1790", "1750", "2970"):
      assert ok(CreateInvoiceItemSchema, self.customer_line(account)), account

  @SCHEMAS_AT_PIN
  def test_refuses_an_account_outside_17xx_29xx(self) -> None:
    for account in ("1510", "3001", "179", "17900"):
      raw = self.customer_line(account)
      assert not ok(CreateInvoiceItemSchema, raw)
      assert any(i["path"] == "accrual_balance_account" and "17xx" in i["message"] for i in issue_messages(CreateInvoiceItemSchema, raw)), account
