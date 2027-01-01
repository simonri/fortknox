"""The company settings operations: src/lib/operations/__tests__/company-settings.test.ts (how the settings are split across the
doors), and each operation's run against the database. What each operation says of itself and accepts is pinned to Accounted in
tests/parity/agent/test_parity_agent_api07_part2.py; the lock operation's webhook cases are in tests/tenancy/test_settings_lock_date_event.py."""

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.common.api_schemas.settings import UpdateSettingsSchema
from api.common.logger import create_logger
from api.common.zod import parse, safe_parse, zod_output
from api.operations import company_settings
from api.operations.company_settings import (
  BOOKKEEPING_LOCK_FIELDS,
  GENERAL_SETTINGS_FIELDS,
  SETTINGS_GET,
  SETTINGS_UPDATE,
  SETTINGS_UPDATE_BOOKKEEPING_LOCK,
  SETTINGS_UPDATE_TAX_PROFILE,
  TAX_PROFILE_FIELDS,
  to_settings_resource,
)
from api.operations.types import Operation, OperationContext, OperationOutcome
from api.settings import settings
from api.tax.deadline_generator import TAX_RELEVANT_FIELDS
from api.tests.fixtures.pg import Seeded, seed_company
from pydantic_core import to_jsonable_python
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Dashboard fields no settings operation writes, and why.
NOT_ON_THE_API = {
  "entity_type": "legal identity, fixed at company creation",
  "org_number": "legal identity, fixed once onboarding is complete",
  "default_our_reference": "exposed as contact_person",
  "ai_flow_enabled": "column dropped in 20260504120000_remove_ai_subsystem",
  "fx_revaluation_monthly": "monthly currency revaluation (#523): dashboard first, behind a flag",
  "preferred_payment_format": "payroll: PATCH /salary/settings",
  "salary_pay_day": "payroll: PATCH /salary/settings",
  "salary_default_bank": "payroll: PATCH /salary/settings",
  "salary_net_rounding": "payroll: PATCH /salary/settings",
  "salary_payslip_show_employer_cost": "payroll: PATCH /salary/settings",
  "salary_payslip_show_breakdown": "payroll: PATCH /salary/settings",
  "salary_calculation_policy": "payroll: PATCH /salary/settings (merged, not replaced)",
  "salary_deviation_period": "payroll: PATCH /salary/settings",
  "salary_regional_support": "payroll: dashboard switch only so far (PH 208)",
  "finance_lease_capitalisation": "K3 kapitel 20 opt-in: dashboard first, behind a flag",
  "direct_booking_enabled": "the company's say over one click (accounted#130): a key cannot switch its own review off",
  "auto_book_customer_payments": "booking customer payments without a person (crm#2226): a key cannot switch on bookings nobody reviews",
}
# Dashboard fields that are not columns but a parameter of one door's save.
DOOR_PARAMETERS = {"accounting_method_correction_reason": SETTINGS_UPDATE_TAX_PROFILE}


def keys(operation: Operation) -> set[str]:
  return set(operation.input.model_fields)


def description(operation: Operation, field: str) -> str:
  return operation.input.model_fields[field].description or ""


def accepted(operation: Operation, field: str, value: Any) -> Any:
  """What the field parses to, or the refusal's first message."""
  parsed = safe_parse(operation.input, {field: value})
  return parsed.error.issues[0].message if parsed.error is not None else getattr(parsed.data, field)


def refuses(operation: Operation, field: str, value: Any) -> bool:
  return safe_parse(operation.input, {field: value}).error is not None


def read_back(field: str, value: Any) -> None:
  assert to_settings_resource("c1", {field: value})[field] == value
  # A row read before the column exists reports it as unset.
  assert to_settings_resource("c1", {})[field] is None


class TestFieldSplit:
  def test_the_bank_app_payment_qr_switch_is_read_and_written_next_to_the_swish_one(self) -> None:
    assert {"invoice_show_payment_qr", "invoice_show_swish"} <= keys(SETTINGS_UPDATE)
    read_back("invoice_show_payment_qr", True)

  def test_a_caller_is_told_that_the_payment_qr_switch_is_superseded(self) -> None:
    assert accepted(SETTINGS_UPDATE, "invoice_show_payment_qr", True) is True
    assert "superseded by invoice_qr_mode" in description(SETTINGS_UPDATE, "invoice_show_payment_qr").lower()

  def test_a_caller_is_told_that_the_company_name_switch_and_placement_are_superseded(self) -> None:
    assert accepted(SETTINGS_UPDATE, "invoice_show_company_name", False) is False
    assert accepted(SETTINGS_UPDATE, "invoice_company_name_position", "footer") == "footer"
    for field in ("invoice_show_company_name", "invoice_company_name_position"):
      assert "superseded by the fixed invoice layout" in description(SETTINGS_UPDATE, field).lower()
    assert "no longer changes the PDF" in description(SETTINGS_UPDATE, "invoice_company_name_position")

  def test_the_invoice_qr_mode_is_read_and_written_and_another_value_refused(self) -> None:
    read_back("invoice_qr_mode", "bank_app")
    assert accepted(SETTINGS_UPDATE, "invoice_qr_mode", "none") == "none"
    assert refuses(SETTINGS_UPDATE, "invoice_qr_mode", "all")

  def test_the_ocr_length_digit_switch_is_read_and_written(self) -> None:
    read_back("invoice_ocr_length_digit", True)
    assert accepted(SETTINGS_UPDATE, "invoice_ocr_length_digit", True) is True
    assert refuses(SETTINGS_UPDATE, "invoice_ocr_length_digit", "yes")
    assert "length digit" in description(SETTINGS_UPDATE, "invoice_ocr_length_digit").lower()

  def test_the_first_preliminary_tax_due_date_is_read_and_written_in_the_tax_profile(self) -> None:
    field = "preliminary_tax_first_due_date"
    assert field in keys(SETTINGS_UPDATE_TAX_PROFILE)
    assert field not in keys(SETTINGS_UPDATE)
    assert field in TAX_RELEVANT_FIELDS
    read_back(field, "2027-02-12")
    assert accepted(SETTINGS_UPDATE_TAX_PROFILE, field, "2027-02-12") == "2027-02-12"
    assert accepted(SETTINGS_UPDATE_TAX_PROFILE, field, None) is None
    assert refuses(SETTINGS_UPDATE_TAX_PROFILE, field, "2027-02-30")
    assert "förfallodag" in description(SETTINGS_UPDATE_TAX_PROFILE, field)

  def test_the_send_order_is_read_and_written(self) -> None:
    read_back("invoice_send_order", ["peppol", "email"])
    assert accepted(SETTINGS_UPDATE, "invoice_send_order", ["kivra", "email"]) == ["kivra", "email"]
    assert accepted(SETTINGS_UPDATE, "invoice_send_order", None) is None
    assert refuses(SETTINGS_UPDATE, "invoice_send_order", ["email", "email"])

  @pytest.mark.parametrize(
    ("field", "valid", "invalid"),
    [("swedbank_signer_id", "123456789ORI0001", "5566778899"), ("swedbank_corporate_pay_id", "123456789CPO0001", "123456789ORI0001")],
  )
  def test_the_swedbank_payment_file_ids_are_read_and_written_in_swedbanks_format_only(self, field: str, valid: str, invalid: str) -> None:
    assert accepted(SETTINGS_UPDATE, field, valid) == valid
    assert refuses(SETTINGS_UPDATE, field, invalid)
    # Swedbank's ISO 1.0 agreement number is refused by name (agent feedback seq 2321961).
    assert "ISO 20022 1.0" in accepted(SETTINGS_UPDATE, field, "065566778899B001")
    assert "assigned by Swedbank" in description(SETTINGS_UPDATE, field)
    read_back(field, valid)

  def test_the_nordea_signer_id_is_read_and_written_letters_and_digits_only(self) -> None:
    assert accepted(SETTINGS_UPDATE, "nordea_signer_id", "nb 10000 123456") == "NB10000123456"
    assert refuses(SETTINGS_UPDATE, "nordea_signer_id", "NB1000/0123")
    assert "assigned by Nordea" in description(SETTINGS_UPDATE, "nordea_signer_id")
    read_back("nordea_signer_id", "NB10000123456")

  def test_every_tax_relevant_field_is_in_the_tax_profile_never_in_the_plain_update(self) -> None:
    assert not keys(SETTINGS_UPDATE) & set(TAX_RELEVANT_FIELDS)
    assert set(TAX_RELEVANT_FIELDS) - {"entity_type"} <= set(TAX_PROFILE_FIELDS)

  def test_the_lock_fields_are_behind_the_lock_only(self) -> None:
    lock = set(BOOKKEEPING_LOCK_FIELDS)
    assert not lock & (keys(SETTINGS_UPDATE) | keys(SETTINGS_UPDATE_TAX_PROFILE))
    assert lock <= keys(SETTINGS_UPDATE_BOOKKEEPING_LOCK)

  def test_every_dashboard_field_has_one_door_or_a_stated_reason_for_none(self) -> None:
    doors = [*GENERAL_SETTINGS_FIELDS, *TAX_PROFILE_FIELDS, *BOOKKEEPING_LOCK_FIELDS]
    assert len(set(doors)) == len(doors)
    parameters = {field for field, door in DOOR_PARAMETERS.items() if field in keys(door)}
    assert set(UpdateSettingsSchema.model_fields) <= {*doors, *NOT_ON_THE_API, *parameters}


class TestTheOrgNumberOfAnEnskildFirma:
  @pytest.mark.parametrize(
    ("entity_type", "org_number", "shown"),
    [
      pytest.param("enskild_firma", "198501011234", "19850101-XXXX", id="a personnummer loses its last four digits"),
      pytest.param(None, "8501011234", "850101-XXXX", id="an unknown legal form is treated as a person"),
      pytest.param("aktiebolag", "5566778899", "5566778899", id="a legal person's org number is public"),
    ],
  )
  def test_is_masked(self, entity_type: str | None, org_number: str, shown: str) -> None:
    assert to_settings_resource("c1", {"entity_type": entity_type, "org_number": org_number})["org_number"] == shown


def test_the_correction_reason_is_never_answered_as_a_setting() -> None:
  assert "accounting_method_correction_reason" not in to_settings_resource("c1", {"accounting_method": "cash", "accounting_method_correction_reason": "x"})
  assert "accounting_method_correction_reason" not in keys(SETTINGS_UPDATE)


class Desk:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.seeded = session, seeded

  async def run(self, operation: Operation, body: dict[str, Any] | None = None, *, dry_run: bool = False, approval: bool = False) -> OperationOutcome:
    """As a door runs it: the input parsed, then the operation."""
    ctx = OperationContext(
      session=self.session,
      company_id=self.seeded.company_id,
      user_id=self.seeded.user_id,
      log=create_logger("test"),
      pending_operation_id=uuid4() if approval else None,
    )
    return await operation.run(ctx, zod_output(parse(operation.input, body or {})), dry_run=dry_run)

  async def answer(self, operation: Operation, body: dict[str, Any] | None = None) -> Any:
    """What the operation answers, held to its output as the door writes it."""
    outcome = await self.run(operation, body)
    assert outcome.ok, outcome
    answered = to_jsonable_python(outcome.data)
    # A Decimal is a number in a response.
    for field in company_settings._NUMBERS:
      answered[field] = None if answered[field] is None else float(answered[field])
    parse(operation.output, answered)
    assert set(answered) == set(operation.output.model_fields)
    return answered

  async def stored(self, field: str) -> Any:
    return (await self.session.execute(text(f"SELECT {field} FROM company_settings WHERE company_id = :c"), {"c": self.seeded.company_id})).scalar_one()


@pytest_asyncio.fixture
async def desk(session: AsyncSession) -> Desk:
  seeded = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, company_name, entity_type, org_number, aktiekapital, antal_aktier)
      VALUES (:c, :u, 'Test AB', 'aktiebolag', '5566778899', 25000, 500)
      ON CONFLICT (company_id) DO UPDATE SET company_name = EXCLUDED.company_name, entity_type = EXCLUDED.entity_type,
        org_number = EXCLUDED.org_number, aktiekapital = EXCLUDED.aktiekapital, antal_aktier = EXCLUDED.antal_aktier
    """),
    {"c": seeded.company_id, "u": seeded.user_id},
  )
  return Desk(session, seeded)


@pytest.mark.asyncio
class TestRuns:
  async def test_get_answers_the_settings_and_the_inbox_address(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "inbox.test")
    resource = await desk.answer(SETTINGS_GET)
    assert (resource["company_id"], resource["company_name"], resource["org_number"], resource["aktiekapital"]) == (
      str(desk.seeded.company_id),
      "Test AB",
      "5566778899",
      25000,
    )
    await desk.session.execute(text("DELETE FROM company_inboxes WHERE company_id = :c"), {"c": desk.seeded.company_id})
    assert (await desk.answer(SETTINGS_GET))["inbox_address"] is None
    await desk.session.execute(
      text("INSERT INTO company_inboxes (company_id, local_part, slug_seed, status) VALUES (:c, 'test-ab-1234', 'test-ab', 'active')"),
      {"c": desk.seeded.company_id},
    )
    assert (await desk.answer(SETTINGS_GET))["inbox_address"] == "test-ab-1234@inbox.test"

  async def test_get_of_a_company_without_settings_is_not_found(self, desk: Desk) -> None:
    await desk.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": desk.seeded.company_id})
    assert (await desk.run(SETTINGS_GET)).code == "NOT_FOUND"

  async def test_update_writes_the_reference_to_its_column_and_a_dry_run_nothing(self, desk: Desk) -> None:
    body = {"contact_person": "Anna Andersson", "invoice_default_notes": "Tack"}
    preview = await desk.run(SETTINGS_UPDATE, body, dry_run=True)
    assert preview.dry_run is True
    assert (preview.preview["contact_person"], preview.preview["changes"], preview.preview["previous"]) == (
      "Anna Andersson",
      body,
      {"contact_person": None, "invoice_default_notes": None},
    )
    assert preview.preview["dimension_codes_will_import"] is False
    assert await desk.stored("default_our_reference") is None

    resource = await desk.answer(SETTINGS_UPDATE, body)
    assert (resource["contact_person"], resource["invoice_default_notes"]) == ("Anna Andersson", "Tack")
    assert await desk.stored("default_our_reference") == "Anna Andersson"

  async def test_update_warns_of_a_vacation_year_that_needs_a_kollektivavtal(self, desk: Desk) -> None:
    body = {"salary_vacation_year_basis": "calendar"}
    for dry_run in (True, False):
      outcome = await desk.run(SETTINGS_UPDATE, body, dry_run=dry_run)
      warnings = outcome.preview["warnings"] if dry_run else outcome.warnings
      assert [warning["code"] for warning in warnings or []] == ["VACATION_YEAR_NEEDS_COLLECTIVE_AGREEMENT"]
    assert (await desk.run(SETTINGS_UPDATE, {"phone": "08-1"})).warnings is None

  async def test_update_is_for_owners_and_admins(self, desk: Desk) -> None:
    await desk.session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c"), {"c": desk.seeded.company_id})
    for dry_run in (True, False):
      assert (await desk.run(SETTINGS_UPDATE, {"phone": "08-1"}, dry_run=dry_run)).code == "FORBIDDEN"

  async def test_update_refuses_with_the_services_code(self, desk: Desk) -> None:
    assert (await desk.run(SETTINGS_UPDATE, {"reminder_days_level_1": 200})).code == "SETTINGS_REMINDER_DAYS_ORDER"

  async def test_the_tax_profile_says_whether_the_deadlines_were_regenerated(self, desk: Desk) -> None:
    body = {"vat_registered": True, "vat_number": "SE556677889901", "moms_period": "quarterly", "preliminary_tax_first_due_date": "2027-02-12"}
    preview = (await desk.run(SETTINGS_UPDATE_TAX_PROFILE, body, dry_run=True)).preview
    assert (preview["deadlines_will_regenerate"], preview["moms_period"]) == (True, "quarterly")
    resource = await desk.answer(SETTINGS_UPDATE_TAX_PROFILE, body)
    assert (resource["deadlines_regenerated"], resource["moms_period"], resource["preliminary_tax_first_due_date"]) == (True, "quarterly", "2027-02-12")
    assert (await desk.run(SETTINGS_UPDATE_TAX_PROFILE, {"aktiekapital": None})).code == "SETTINGS_SHARE_CAPITAL_PAIR"

  async def test_an_approved_save_says_so_and_names_the_operation(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    save = company_settings.update_company_settings

    async def spy(*args: Any, **options: Any) -> Any:
      seen.append(options)
      return await save(*args, **options)

    monkeypatch.setattr(company_settings, "update_company_settings", spy)
    for approval in (False, True):
      await desk.run(SETTINGS_UPDATE_TAX_PROFILE, {"f_skatt": True}, approval=approval)
    assert [(options["via"], options["pending_operation_id"] is not None) for options in seen] == [("api", False), ("approval", True)]

  async def test_the_lock_is_set_and_moved_back_with_a_warning(self, desk: Desk) -> None:
    resource = await desk.answer(SETTINGS_UPDATE_BOOKKEEPING_LOCK, {"bookkeeping_locked_through": "2026-06-30", "auto_lock_period_days": 30})
    assert (resource["bookkeeping_locked_through"], resource["auto_lock_period_days"]) == ("2026-06-30", 30)
    preview = (await desk.run(SETTINGS_UPDATE_BOOKKEEPING_LOCK, {"bookkeeping_locked_through": "2026-04-30"}, dry_run=True)).preview
    assert (preview["previous"], "reopened_filed_vat_periods" in preview) == ({"bookkeeping_locked_through": "2026-06-30"}, False)
    moved = await desk.run(SETTINGS_UPDATE_BOOKKEEPING_LOCK, {"bookkeeping_locked_through": None})
    assert [warning["code"] for warning in moved.warnings or []] == ["BOOKKEEPING_LOCK_MOVED_BACKWARDS"]
    assert await desk.stored("bookkeeping_locked_through") is None

  async def test_the_lock_refuses_to_reopen_a_filed_vat_period_until_it_is_acknowledged(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    async def reopened(*_args: Any) -> list[dict[str, Any]]:
      return [{"tax_period": "2026-Q2", "period_start": "2026-04-01", "period_end": "2026-06-30", "filed_on": "2026-08-12"}]

    await desk.answer(SETTINGS_UPDATE_BOOKKEEPING_LOCK, {"bookkeeping_locked_through": "2026-06-30"})
    monkeypatch.setattr(company_settings, "filed_vat_periods_reopened_by", reopened)
    body = {"bookkeeping_locked_through": "2026-04-30"}
    for dry_run, unacknowledged in ((True, body), (False, body), (False, {**body, "acknowledge_filed_vat_periods": False})):
      refused = await desk.run(SETTINGS_UPDATE_BOOKKEEPING_LOCK, unacknowledged, dry_run=dry_run)
      assert (refused.code, refused.details["filed_periods"][0]["tax_period"]) == ("BOOKKEEPING_LOCK_REOPENS_FILED_VAT", "2026-Q2")
      assert "2026-Q2" in (refused.message_sv or "")
    assert await desk.stored("bookkeeping_locked_through") == date(2026, 6, 30)

    acknowledged = {**body, "acknowledge_filed_vat_periods": True}
    assert (await desk.answer(SETTINGS_UPDATE_BOOKKEEPING_LOCK, acknowledged))["bookkeeping_locked_through"] == "2026-04-30"
