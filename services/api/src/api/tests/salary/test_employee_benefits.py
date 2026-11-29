"""Port of src/lib/salary/__tests__/employee-benefits.test.ts (34 cases): the employee benefit commands (payroll
gap-closure 5). Bike derivation, the merged validity-period check, the bike-only annual_market_value rule, dry-run
outcomes that never write, hard-delete hit/no-op reporting, Postgres error mapping, and the v1 resource mapper.

The TS queued Supabase results and asserted the mock's calls; here every case runs on real rows. A queued failure is
a temp trigger raising that SQLSTATE (refuse) or the table renamed away (a failed read); PostgREST's zero-row
.single() (PGRST116) is a BEFORE trigger skipping the write. "No write happened" is asserted on the rows, with a
refusing trigger proving the write path was never reached.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.api_schemas.salary import BENEFIT_PERIOD_ORDER_MESSAGE
from api.models.user import User
from api.salary.employee_benefits import (
  ANNUAL_MARKET_VALUE_BIKE_ONLY_MESSAGE,
  build_employee_benefit_insert,
  create_employee_benefit,
  delete_employee_benefit,
  is_benefit_period_ordered,
  list_employee_benefits,
  to_employee_benefit_resource,
  update_employee_benefit,
)
from api.tests.salary.conftest import (
  count,
  insert_employee,
  insert_line_item,
  insert_row,
  insert_run,
  insert_run_employee,
  refuse,
  rename_table,
  row,
  skip_writes,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

EMPLOYEE_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
BENEFIT_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

STORED: dict[str, Any] = {
  "id": BENEFIT_ID,
  "employee_id": EMPLOYEE_ID,
  "benefit_type": "other",
  "description": "Friskvård",
  "monthly_value": 500,
  "valid_from": "2026-06-01",
  "valid_to": "2026-12-31",
  "metadata": {},
  "is_active": True,
  "created_at": "2026-05-01T08:00:00Z",
  "updated_at": "2026-05-01T08:00:00Z",
}


async def _benefit(session: AsyncSession, company: UUID, user: User, employee: UUID, **values: Any) -> UUID:
  metadata = values.pop("metadata", {})
  return await insert_row(
    session,
    "employee_benefits",
    {
      "employee_id": employee,
      "company_id": company,
      "user_id": user.id,
      "benefit_type": "other",
      "description": "Friskvård",
      "monthly_value": 500,
      "valid_from": date(2026, 6, 1),
      "valid_to": date(2026, 12, 31),
      "metadata": json.dumps(metadata),
      **values,
    },
  )


async def _stored(session: AsyncSession, company: UUID, user: User, **values: Any) -> tuple[UUID, UUID]:
  employee = await insert_employee(session, company, user.id)
  return employee, await _benefit(session, company, user, employee, **values)


async def _benefits(session: AsyncSession, employee: UUID) -> int:
  return await count(session, "SELECT count(*) FROM employee_benefits WHERE employee_id = :e", e=employee)


class TestBuildEmployeeBenefitInsert:
  def test_stores_the_supplied_monthly_value_for_non_bike_types_with_defaults_filled_in(self) -> None:
    built = build_employee_benefit_insert({"benefit_type": "car", "description": "Bilförmån", "monthly_value": 4275, "valid_from": "2026-01-01"}, EMPLOYEE_ID)
    assert built == {
      "employee_id": EMPLOYEE_ID,
      "benefit_type": "car",
      "description": "Bilförmån",
      "monthly_value": 4275,
      "valid_from": "2026-01-01",
      "valid_to": None,
      "metadata": {},
      "is_active": True,
    }

  def test_derives_the_bike_monthly_value_from_annual_market_value_and_records_the_inputs(self) -> None:
    # (15 000 - 3 000 tax-free) / 12 = 1 000 kr/month.
    built = build_employee_benefit_insert(
      {"benefit_type": "bike", "description": "Cykelförmån", "annual_market_value": 15000, "valid_from": "2026-03-01", "metadata": {"model": "Crescent"}},
      EMPLOYEE_ID,
    )
    assert built["monthly_value"] == 1000
    assert built["metadata"] == {"model": "Crescent", "annual_market_value": 15000, "annual_taxable": 12000, "tax_free_portion": 3000}

  def test_keeps_an_explicit_monthly_value_on_a_bike_row_when_no_annual_value_is_given(self) -> None:
    built = build_employee_benefit_insert({"benefit_type": "bike", "description": "Cykelförmån", "monthly_value": 250, "valid_from": "2026-03-01"}, EMPLOYEE_ID)
    assert built["monthly_value"] == 250
    assert built["metadata"] == {}


class TestIsBenefitPeriodOrdered:
  def test_is_inclusive_and_treats_a_null_valid_to_as_open_ended(self) -> None:
    assert is_benefit_period_ordered("2026-06-01", "2026-06-01") is True
    assert is_benefit_period_ordered("2026-06-01", "2026-05-31") is False
    assert is_benefit_period_ordered("2026-06-01", None) is True
    assert is_benefit_period_ordered(None, "2026-05-31") is True


@pytest.mark.asyncio
class TestListEmployeeBenefits:
  async def test_returns_employee_not_found_for_an_unknown_employee(self, session: AsyncSession, company: UUID) -> None:
    # employee_benefits is never read: with the table gone the answer is still the employee's.
    await rename_table(session, "employee_benefits")
    assert await list_employee_benefits(session, company_id=company, employee_id=EMPLOYEE_ID) == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_lists_rows_for_the_employee(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, active = await _stored(session, company, user)
    inactive = await _benefit(session, company, user, employee, is_active=False, valid_from=date(2026, 1, 1))
    other = await insert_employee(session, company, user.id, personnummer="190101010008")
    await _benefit(session, company, user, other)
    result = await list_employee_benefits(session, company_id=company, employee_id=str(employee))
    assert result["ok"] is True
    # Without a filter both active and inactive rows come back, only this employee's.
    assert [r["id"] for r in result["data"]] == [str(active), str(inactive)]
    assert result["data"][0]["description"] == "Friskvård" and result["data"][0]["monthly_value"] == 500

  async def test_applies_the_is_active_filter_when_asked(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, _ = await _stored(session, company, user)
    inactive = await _benefit(session, company, user, employee, is_active=False)
    result = await list_employee_benefits(session, company_id=company, employee_id=str(employee), active=False)
    assert [r["id"] for r in result["data"]] == [str(inactive)]

  async def test_maps_a_read_failure_to_internal_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    await rename_table(session, "employee_benefits")
    result = await list_employee_benefits(session, company_id=company, employee_id=str(employee))
    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"


INPUT: dict[str, Any] = {"benefit_type": "car", "description": "Bilförmån", "monthly_value": 4275, "valid_from": "2026-01-01"}


@pytest.mark.asyncio
class TestCreateEmployeeBenefit:
  async def test_returns_employee_not_found_before_touching_employee_benefits(self, session: AsyncSession, user: User, company: UUID) -> None:
    await rename_table(session, "employee_benefits")
    result = await create_employee_benefit(session, company_id=company, employee_id=EMPLOYEE_ID, user_id=user.id, body=INPUT)
    assert result == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_inserts_the_row_with_tenancy_columns_and_returns_it(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    result = await create_employee_benefit(session, company_id=company, employee_id=str(employee), user_id=user.id, body=INPUT)
    assert result["ok"] is True and result["data"]["committed"] is True
    assert result["data"]["row"]["monthly_value"] == 4275
    stored = await row(session, "employee_benefits", result["data"]["row"]["id"])
    assert (
      stored["employee_id"],
      stored["company_id"],
      stored["user_id"],
      stored["benefit_type"],
      stored["monthly_value"],
      stored["valid_to"],
      stored["is_active"],
    ) == (
      employee,
      company,
      user.id,
      "car",
      Decimal("4275.00"),
      None,
      True,
    )

  async def test_dry_run_returns_the_derived_preview_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    await refuse(session, "employee_benefits", when="BEFORE INSERT")
    result = await create_employee_benefit(
      session,
      company_id=company,
      employee_id=str(employee),
      user_id=user.id,
      body={"benefit_type": "bike", "description": "Cykelförmån", "annual_market_value": 15000, "valid_from": "2026-03-01"},
      dry_run=True,
    )
    assert result["ok"] is True and result["data"]["committed"] is False
    assert result["data"]["preview"]["monthly_value"] == 1000
    assert result["data"]["preview"]["metadata"]["annual_market_value"] == 15000
    assert await _benefits(session, employee) == 0

  async def test_maps_a_check_violation_on_insert_to_validation_error_with_the_raw_text_in_details(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    employee = await insert_employee(session, company, user.id)
    message = 'violates check constraint "employee_benefits_check"'
    await refuse(session, "employee_benefits", when="BEFORE INSERT", message=message, errcode="23514")
    result = await create_employee_benefit(session, company_id=company, employee_id=str(employee), user_id=user.id, body=INPUT)
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": {"message": message, "pg_code": "23514"}}

  async def test_maps_an_rls_denial_to_db_permission_denied_and_anything_else_to_internal_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee = await insert_employee(session, company, user.id)
    await refuse(session, "employee_benefits", when="BEFORE INSERT", message="permission denied", errcode="42501")
    denied = await create_employee_benefit(session, company_id=company, employee_id=str(employee), user_id=user.id, body=INPUT)
    assert denied["ok"] is False and denied["code"] == "DB_PERMISSION_DENIED"

    await session.execute(_drop_refusals("employee_benefits"))
    await refuse(session, "employee_benefits", when="BEFORE INSERT", message="connection failure", errcode="08006")
    failed = await create_employee_benefit(session, company_id=company, employee_id=str(employee), user_id=user.id, body=INPUT)
    assert failed["ok"] is False and failed["code"] == "INTERNAL_ERROR"


def _drop_refusals(table: str) -> Any:
  """Drop every refuse_<table>_* trigger the test added."""
  return text(
    "DO $$ DECLARE t record; BEGIN FOR t IN SELECT tgname FROM pg_trigger WHERE tgrelid = '"
    + table
    + "'::regclass AND tgname LIKE 'refuse_%' LOOP EXECUTE format('DROP TRIGGER %I ON "
    + table
    + "', t.tgname); END LOOP; END $$"
  )


@pytest.mark.asyncio
class TestUpdateEmployeeBenefit:
  async def test_returns_not_found_when_the_row_is_not_on_the_employee(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    missing = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(uuid4()), patch={"monthly_value": 100})
    assert missing == {"ok": False, "code": "NOT_FOUND", "details": {"resource": "employee_benefit"}}

    # The row vanished between the read and the update (PostgREST's PGRST116 on .single()).
    await skip_writes(session, "employee_benefits")
    single = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"monthly_value": 100})
    assert single["ok"] is False and single["code"] == "NOT_FOUND"

  async def test_reports_a_failed_lookup_as_internal_error_not_not_found(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    await rename_table(session, "employee_benefits")
    result = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"monthly_value": 100})
    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"

  async def test_rejects_a_valid_to_only_patch_that_predates_the_stored_valid_from_before_writing(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    employee, benefit = await _stored(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE UPDATE")
    result = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"valid_to": "2026-05-31"})
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "valid_to", "message": BENEFIT_PERIOD_ORDER_MESSAGE}}

  async def test_rejects_a_valid_from_only_patch_that_postdates_the_stored_valid_to(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    result = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"valid_from": "2027-01-01"})
    assert result["ok"] is False and result["code"] == "VALIDATION_ERROR"

  async def test_accepts_valid_to_null_and_equal_dates(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    cleared = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"valid_to": None})
    assert cleared["ok"] is True
    assert (await row(session, "employee_benefits", benefit))["valid_to"] is None

    equal = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"valid_to": "2026-06-01"})
    assert equal["ok"] is True
    assert (await row(session, "employee_benefits", benefit))["valid_to"] == date(2026, 6, 1)

  async def test_refuses_annual_market_value_on_a_non_bike_row(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE UPDATE")
    result = await update_employee_benefit(
      session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"annual_market_value": 12000}
    )
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": "annual_market_value", "message": ANNUAL_MARKET_VALUE_BIKE_ONLY_MESSAGE}}

  async def test_re_derives_the_bike_monthly_value_and_merges_metadata_on_annual_market_value(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(
      session,
      company,
      user,
      benefit_type="bike",
      monthly_value=1000,
      metadata={"model": "Crescent", "annual_market_value": 15000, "annual_taxable": 12000, "tax_free_portion": 3000},
    )
    result = await update_employee_benefit(
      session,
      company_id=company,
      employee_id=str(employee),
      benefit_id=str(benefit),
      patch={"annual_market_value": 21000, "monthly_value": 999, "metadata": {"colour": "red"}},
    )
    assert result["ok"] is True
    stored = await row(session, "employee_benefits", benefit)
    # (21 000 - 3 000) / 12 = 1 500: the derived value wins over monthly_value.
    assert stored["monthly_value"] == Decimal("1500.00")
    assert stored["metadata"] == {"model": "Crescent", "colour": "red", "annual_market_value": 21000, "annual_taxable": 18000, "tax_free_portion": 3000}

  async def test_dry_run_returns_the_merged_row_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE UPDATE")
    before = (await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={}))["data"]["row"]
    result = await update_employee_benefit(
      session,
      company_id=company,
      employee_id=str(employee),
      benefit_id=str(benefit),
      patch={"is_active": False, "description": "Friskvård (avslutad)"},
      dry_run=True,
    )
    assert result["ok"] is True and result["data"]["committed"] is False
    assert result["data"]["preview"] == {**before, "is_active": False, "description": "Friskvård (avslutad)"}
    assert (await row(session, "employee_benefits", benefit))["is_active"] is True

  async def test_maps_a_check_violation_on_the_update_to_the_period_message_and_pgrst116_to_not_found(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    employee, benefit = await _stored(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE UPDATE", message='violates check constraint "employee_benefits_check"', errcode="23514")
    check = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"monthly_value": 100})
    assert check["ok"] is False and check["code"] == "VALIDATION_ERROR"
    assert {k: check["details"][k] for k in ("field", "message", "pg_code")} == {
      "field": "valid_to",
      "message": BENEFIT_PERIOD_ORDER_MESSAGE,
      "pg_code": "23514",
    }

    await session.execute(_drop_refusals("employee_benefits"))
    await skip_writes(session, "employee_benefits")
    gone = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"monthly_value": 100})
    assert gone["ok"] is False and gone["code"] == "NOT_FOUND"

  async def test_treats_an_empty_patch_as_a_no_op_and_returns_the_stored_row(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE UPDATE")
    result = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={})
    listed = await list_employee_benefits(session, company_id=company, employee_id=str(employee))
    assert result == {"ok": True, "data": {"committed": True, "row": listed["data"][0]}}

  async def test_returns_the_updated_row_on_the_happy_path(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    result = await update_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), patch={"monthly_value": 100})
    assert result["ok"] is True and result["data"]["committed"] is True
    assert result["data"]["row"]["monthly_value"] == 100


# The NO ACTION foreign key's refusal, as PostgREST surfaced it (#2801).
FK_VIOLATION = (
  'update or delete on table "employee_benefits" violates foreign key constraint "salary_line_items_source_benefit_id_fkey" on table "salary_line_items"'
)


async def _derived_line(session: AsyncSession, company: UUID, user: User, employee: UUID, benefit: UUID, month: int = 7) -> None:
  run = await insert_run(session, company, user.id, period_month=month)
  sre = await insert_run_employee(session, company, run, employee)
  await insert_line_item(session, company, sre, item_type="benefit_other", amount=500, source_benefit_id=benefit)


@pytest.mark.asyncio
class TestDeleteEmployeeBenefit:
  async def test_reports_a_hit_when_a_row_came_back_from_the_delete(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE UPDATE")
    result = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit))
    assert result == {"ok": True, "data": {"committed": True, "deleted": True}}
    assert await _benefits(session, employee) == 0

  async def test_reports_a_no_op_when_nothing_matched(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, _ = await _stored(session, company, user)
    result = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(uuid4()))
    assert result == {"ok": True, "data": {"committed": True, "deleted": False}}
    assert await _benefits(session, employee) == 1

  async def test_dry_run_returns_the_row_that_would_go_or_not_found_without_deleting(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    listed = await list_employee_benefits(session, company_id=company, employee_id=str(employee))
    found = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit), dry_run=True)
    assert found == {"ok": True, "data": {"committed": False, "preview": listed["data"][0]}}
    assert await _benefits(session, employee) == 1

    missing = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(uuid4()), dry_run=True)
    assert missing["ok"] is False and missing["code"] == "NOT_FOUND"

  async def test_deactivates_instead_of_deleting_when_a_payslip_line_already_derives_from_the_row(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    employee, benefit = await _stored(session, company, user)
    await _derived_line(session, company, user, employee, benefit)
    await refuse(session, "employee_benefits", when="BEFORE DELETE")
    result = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit))
    assert result == {"ok": True, "data": {"committed": True, "deleted": False, "deactivated": True}}
    assert (await row(session, "employee_benefits", benefit))["is_active"] is False

  async def test_deactivates_when_a_line_is_derived_after_the_count_the_foreign_key_refuses_the_delete(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # The race the count could never close: it read 0, a recalculation then committed a derived line, and the delete
    # met the NO ACTION key (23503).
    employee, benefit = await _stored(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE DELETE", message=FK_VIOLATION, errcode="23503")
    result = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit))
    assert result == {"ok": True, "data": {"committed": True, "deleted": False, "deactivated": True}}
    assert (await row(session, "employee_benefits", benefit))["is_active"] is False

  async def test_reports_a_deactivate_that_matched_nothing_as_neither_deleted_nor_deactivated(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    await _derived_line(session, company, user, employee, benefit)
    await skip_writes(session, "employee_benefits")
    counted = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit))
    assert counted == {"ok": True, "data": {"committed": True, "deleted": False, "deactivated": False}}

    # Same answer when the refusal came from the key rather than the count.
    other = await _benefit(session, company, user, employee)
    await refuse(session, "employee_benefits", when="BEFORE DELETE", message=FK_VIOLATION, errcode="23503")
    refused = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(other))
    assert refused == {"ok": True, "data": {"committed": True, "deleted": False, "deactivated": False}}

  async def test_maps_a_failed_deactivate_after_a_23503_through_the_write_error_mapper(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE DELETE", message=FK_VIOLATION, errcode="23503")
    await refuse(session, "employee_benefits", when="BEFORE UPDATE", message="permission denied", errcode="42501")
    result = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit))
    assert result["ok"] is False and result["code"] == "DB_PERMISSION_DENIED"

  async def test_maps_a_failure_on_the_referencing_line_count_to_internal_error_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    employee, benefit = await _stored(session, company, user)
    await rename_table(session, "salary_line_items")
    result = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit))
    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"
    stored = await row(session, "employee_benefits", benefit)
    assert stored["is_active"] is True

  async def test_maps_a_delete_failure_that_is_not_a_foreign_key_refusal_to_internal_error_without_deactivating(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    employee, benefit = await _stored(session, company, user)
    await refuse(session, "employee_benefits", when="BEFORE DELETE", message="connection failure", errcode="08006")
    result = await delete_employee_benefit(session, company_id=company, employee_id=str(employee), benefit_id=str(benefit))
    assert result["ok"] is False and result["code"] == "INTERNAL_ERROR"
    assert (await row(session, "employee_benefits", benefit))["is_active"] is True


class TestToEmployeeBenefitResource:
  def test_qualifies_the_id_and_lifts_annual_market_value_out_of_metadata(self) -> None:
    bike = to_employee_benefit_resource(
      {**STORED, "benefit_type": "bike", "metadata": {"annual_market_value": 15000, "annual_taxable": 12000, "tax_free_portion": 3000}}
    )
    assert bike["employee_benefit_id"] == BENEFIT_ID
    assert "id" not in bike
    assert "employee_id" not in bike
    assert bike["annual_market_value"] == 15000

    car = to_employee_benefit_resource({**STORED, "benefit_type": "car"})
    assert car["annual_market_value"] is None
