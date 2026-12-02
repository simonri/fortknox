"""Port of src/lib/api/__tests__/schemas-accrued-cost.test.ts: upplupen kostnad (29xx) on supplier invoice lines, the
account range and the "months before the invoice month" rule, beside the general rule that a period lying only in
the invoice month is refused.

The cases that need lib/api/schemas.ts at the pin are behind_pin until platform.delta.03 brings it there."""

import re
from typing import Any

import pytest

from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.common.zod import safe_parse
from api.tests.port_manifest import behind_pin

SCHEMAS_AT_PIN = behind_pin("files", "src/lib/api/schemas.ts", "upplupen kostnad (29xx) and the past-months 17xx rule on supplier lines")

@pytest.fixture(autouse=True)
def _vat_owner_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  """vat's treatmentDeductsInputVat, which the supplier schema's refine reads, through purchasing's owner fake while
  vat is unported."""
  from api.common.api_schemas import purchasing as purchasing_schemas
  from api.tests.ledger.owner_fakes import fake_if_stubbed
  from api.tests.purchasing.purchasing_fakes import default_vat_rate_for_treatment, treatment_deducts_input_vat

  fake_if_stubbed(monkeypatch, purchasing_schemas, "treatment_deducts_input_vat", treatment_deducts_input_vat)
  fake_if_stubbed(monkeypatch, purchasing_schemas, "default_vat_rate_for_treatment", default_vat_rate_for_treatment)



def invoice(item: dict[str, Any], **overrides: Any) -> dict[str, Any]:
  return {
    "supplier_id": "00000000-0000-4000-8000-000000000001",
    "supplier_invoice_number": "EL-2026-10",
    "invoice_date": "2026-10-05",
    "due_date": "2026-11-04",
    "items": [{"description": "El", "amount": 3000, "account_number": "5020", **item}],
    **overrides,
  }


def period(start: str, end: str, account: str | None = None, **extra: Any) -> dict[str, Any]:
  item: dict[str, Any] = {"accrual_period_start": start, "accrual_period_end": end, **extra}
  if account is not None:
    item["accrual_balance_account"] = account
  return item


def issues(raw: Any) -> list[dict[str, str]]:
  result = safe_parse(CreateSupplierInvoiceSchema, raw)
  if result.success or result.error is None:
    return []
  return [{"path": ".".join(str(p) for p in i.path), "message": i.message} for i in result.error.issues]


def ok(raw: Any) -> bool:
  return safe_parse(CreateSupplierInvoiceSchema, raw).success


class TestPeriodiseringBalanceAccount:
  def test_accepts_a_17xx_forutbetald_kostnad_as_before(self) -> None:
    assert ok(invoice(period("2026-10-01", "2027-09-30", "1730")))

  @SCHEMAS_AT_PIN
  def test_accepts_a_29xx_upplupen_kostnad_for_months_before_the_invoice_month(self) -> None:
    for account in ("2990", "2960"):
      assert ok(invoice(period("2026-07-01", "2026-09-30", account))), account

  @SCHEMAS_AT_PIN
  def test_accepts_a_single_month_29xx_period_before_the_invoice_month(self) -> None:
    raw = invoice(period("2026-09-01", "2026-09-30", "2990"))
    assert issues(raw) == []
    assert ok(raw)

  @SCHEMAS_AT_PIN
  def test_refuses_a_29xx_period_lying_only_in_the_invoice_month(self) -> None:
    raw = invoice(period("2026-10-01", "2026-10-31", "2990"))
    assert not ok(raw)
    assert any(i["path"] == "items.0.accrual_period_end" and re.search(r"Dela raden", i["message"]) for i in issues(raw))

  @SCHEMAS_AT_PIN
  def test_accepts_a_previous_fiscal_year_period_nov_dec_cost_on_a_january_invoice(self) -> None:
    assert ok(invoice(period("2025-11-01", "2025-12-31", "2990"), invoice_date="2026-01-20", due_date="2026-02-19"))

  @SCHEMAS_AT_PIN
  def test_refuses_a_29xx_period_that_runs_into_the_invoice_month_asking_for_a_split(self) -> None:
    raw = invoice(period("2026-09-01", "2026-10-31", "2990"))
    assert not ok(raw)
    found = issues(raw)
    assert len(found) == 1
    assert found[0]["path"] == "items.0.accrual_period_end"
    assert re.search(r"Dela raden", found[0]["message"])

  def test_refuses_a_29xx_period_that_lies_after_the_invoice_month(self) -> None:
    assert not ok(invoice(period("2026-11-01", "2026-12-31", "2990")))

  def test_leaves_a_17xx_period_over_the_invoice_month_alone(self) -> None:
    assert ok(invoice(period("2026-09-01", "2026-12-31", "1790")))

  def test_refuses_a_balance_account_outside_17xx_29xx(self) -> None:
    raw = invoice(period("2026-07-01", "2026-09-30", "2440"))
    assert not ok(raw)
    assert issues(raw)[0]["path"] == "items.0.accrual_balance_account"


class TestA17xxDeferralOfPastMonths:
  """accounted#113: a förutbetald kostnad (17xx) of months that ended before the invoice month would book them all
  on the invoice date."""

  @SCHEMAS_AT_PIN
  def test_refuses_aug_sep_on_1790_on_an_october_invoice_naming_2990_on_the_account_field(self) -> None:
    raw = invoice(period("2026-08-01", "2026-09-30", "1790"))
    assert not ok(raw)
    found = issues(raw)
    assert len(found) == 1
    assert found[0]["path"] == "items.0.accrual_balance_account"
    assert re.search(r"välj 2990", found[0]["message"])

  @SCHEMAS_AT_PIN
  def test_names_2960_for_a_rantekostnad_84xx(self) -> None:
    found = issues(invoice(period("2026-07-01", "2026-09-30", "1740", account_number="8410")))
    assert len(found) == 1
    assert re.search(r"välj 2960", found[0]["message"])

  def test_accepts_the_same_period_with_the_account_omitted_the_server_picks_2990(self) -> None:
    assert issues(invoice(period("2026-08-01", "2026-09-30"))) == []

  def test_accepts_a_17xx_period_that_overlaps_the_invoice_month(self) -> None:
    assert issues(invoice(period("2026-09-01", "2026-11-30", "1790"))) == []
