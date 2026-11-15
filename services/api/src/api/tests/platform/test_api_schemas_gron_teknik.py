"""Port of src/lib/api/__tests__/schemas-gron-teknik.test.ts: the invoice wire schemas accept gron_teknik, refuse
unknown kinds and carry the grön teknik completeness rules; the HUS payout file stays ROT/RUT only."""

from typing import Any

import pytest
from api.common.api_schemas.invoices import CreateInvoiceItemSchema, CreateInvoiceSchema, HouseworkTypeSchema, RotRutPayoutFileSchema, UpdateInvoiceSchema
from api.common.zod import parse, safe_parse
from api.invoices.service import DEDUCTION_LINE_ERRORS
from api.tests.platform.api_schemas_helpers import ok

UUID = "00000000-0000-4000-8000-000000000001"
DEDUCTION_STUB = "api.invoices.service.deduction_line_issues"


def invoice(items: list[Any], **extra: Any) -> dict[str, Any]:
  return {"customer_id": UUID, "invoice_date": "2026-09-15", "due_date": "2026-10-15", "currency": "SEK", "items": items, **extra}


def gron_line(**extra: Any) -> dict[str, Any]:
  return {
    "description": "Montage solceller",
    "quantity": 1,
    "unit": "st",
    "unit_price": 20000,
    "deduction_type": "gron_teknik",
    "work_type": "INSTALLATION_SOLCELLER",
    "labor_hours": 24,
    **extra,
  }


def issues_of(schema: Any, raw: Any) -> list[dict[str, str]]:
  result = safe_parse(schema, raw)
  if result.success or result.error is None:
    return []
  return [{"path": ".".join(str(p) for p in i.path), "message": i.message} for i in result.error.issues]


class TestCreateInvoiceSchemaGronTeknik:
  @pytest.mark.needs_stub(DEDUCTION_STUB)
  def test_accepts_a_labour_row_with_hours_and_a_material_row_without(self) -> None:
    assert ok(CreateInvoiceSchema, invoice([gron_line(), gron_line(unit_price=60000, labor_hours=None)]))

  def test_refuses_an_unknown_deduction_kind(self) -> None:
    for kind in ["gron", "GRON_TEKNIK", "green"]:
      assert not ok(CreateInvoiceItemSchema, gron_line(deduction_type=kind))

  @pytest.mark.needs_stub(DEDUCTION_STUB)
  def test_points_a_missing_or_foreign_installation_type_at_the_row(self) -> None:
    assert issues_of(CreateInvoiceSchema, invoice([gron_line(work_type=None)])) == [
      {"path": "items.0.work_type", "message": DEDUCTION_LINE_ERRORS["gronTeknikWorkTypeMissing"]}
    ]
    assert issues_of(CreateInvoiceSchema, invoice([gron_line(work_type="BYGG")])) == [
      {"path": "items.0.work_type", "message": DEDUCTION_LINE_ERRORS["gronTeknikWorkTypeMismatch"]}
    ]

  @pytest.mark.needs_stub(DEDUCTION_STUB)
  def test_requires_hours_on_at_least_one_row_per_installation_type_anchored_on_its_first_row(self) -> None:
    raw = invoice([gron_line(), gron_line(work_type="INSTALLATION_LAGRING", labor_hours=None), gron_line(work_type="INSTALLATION_LAGRING", labor_hours=0)])
    assert issues_of(CreateInvoiceSchema, raw) == [{"path": "items.1.labor_hours", "message": DEDUCTION_LINE_ERRORS["gronTeknikHoursMissing"]}]

  @pytest.mark.needs_stub(DEDUCTION_STUB)
  def test_refuses_gron_teknik_and_rot_on_one_invoice(self) -> None:
    rot = gron_line(deduction_type="rot", work_type="EL", labor_hours=2)
    assert issues_of(CreateInvoiceSchema, invoice([rot, gron_line()])) == [
      {"path": "items.1.deduction_type", "message": DEDUCTION_LINE_ERRORS["gronTeknikMixed"]}
    ]

  def test_does_not_apply_to_quotes_where_the_server_never_books_a_deduction(self) -> None:
    raw = invoice([gron_line(work_type=None, labor_hours=None)], document_type="quote", valid_until="2026-10-15")
    assert ok(CreateInvoiceSchema, raw)

  @pytest.mark.needs_stub("api.bookkeeping.service.count_calendar_months")
  def test_refuses_a_gron_teknik_row_with_an_accrual_period_naming_gron_teknik(self) -> None:
    raw = gron_line(accrual_period_start="2026-10-01", accrual_period_end="2027-03-31", accrual_balance_account="2970")
    assert {"path": "accrual_period_start", "message": "Rader med grön teknik kan inte periodiseras"} in issues_of(CreateInvoiceItemSchema, raw)

  @pytest.mark.needs_stub(DEDUCTION_STUB)
  def test_applies_to_update_invoice_schema_too(self) -> None:
    assert not ok(UpdateInvoiceSchema, invoice([gron_line(labor_hours=None)]))
    assert ok(UpdateInvoiceSchema, invoice([gron_line()]))


class TestRotRutPayoutFileSchema:
  def test_refuses_gron_teknik_and_keeps_rot_and_rut(self) -> None:
    def body(deduction_type: str) -> dict[str, Any]:
      return {"deduction_type": deduction_type, "invoice_ids": [UUID]}

    assert not ok(RotRutPayoutFileSchema, body("gron_teknik"))
    assert ok(RotRutPayoutFileSchema, body("rot"))
    assert ok(RotRutPayoutFileSchema, body("rut"))


class TestHouseworkTypeSchemaInstallationTypes:
  @pytest.mark.needs_stub("api.invoices.service.normalize_housework_type")
  def test_accepts_and_upper_cases_the_gron_teknik_codes(self) -> None:
    assert parse(HouseworkTypeSchema, "installation_lagring") == "INSTALLATION_LAGRING"
    assert parse(HouseworkTypeSchema, "INSTALLATION_SOLCELLER") == "INSTALLATION_SOLCELLER"

  @pytest.mark.needs_stub("api.invoices.service.normalize_housework_type")
  def test_still_refuses_a_bare_gron_teknik_kind_and_lists_the_installation_codes_in_its_message(self) -> None:
    result = safe_parse(HouseworkTypeSchema, "GRON_TEKNIK")
    assert not result.success
    assert result.error is not None
    assert "INSTALLATION_LADDPUNKT" in result.error.issues[0].message
