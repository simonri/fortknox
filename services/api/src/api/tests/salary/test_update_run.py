"""Port of src/lib/salary/__tests__/update-run.test.ts (8 cases) with what Fortknox pinned before it existed: the draft run header update's
field rules, the draft-only gate and its optimistic lock, the dry run, and the calculation_breakdown clear a supplied
payment_date makes."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary import update_run
from api.salary.update_run import update_draft_salary_run
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee, refuse, row
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

UNKNOWN = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


async def draft_run(session: AsyncSession, user: User, company: UUID, **values: Any) -> tuple[UUID, UUID]:
  """A draft July 2026 run (payment 2026-07-25, series L) with one calculated employee."""
  run_id = await insert_run(session, company, user.id, voucher_series="L", notes="Juli", **values)
  employee = await insert_employee(session, company, user.id)
  sre = await insert_run_employee(session, company, run_id, employee)
  await session.execute(text("UPDATE salary_run_employees SET calculation_breakdown = '{\"steps\": []}'::jsonb WHERE id = :id"), {"id": sre})
  return run_id, sre


async def update(session: AsyncSession, company: UUID, run_id: UUID | str, patch: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
  """The result without `row`, which TestRow covers."""
  result = await update_draft_salary_run(session, company_id=company, salary_run_id=str(run_id), patch=patch, dry_run=dry_run)
  if result["ok"]:
    assert result["data"].pop("row")["id"] == str(run_id)
  return result


@pytest.mark.asyncio
class TestValidation:
  @pytest.mark.parametrize(
    ("patch", "field", "message", "message_sv"),
    [
      ({"payment_date": "2026-7-25"}, "payment_date", "Expected YYYY-MM-DD date format", "Ogiltigt datum (ÅÅÅÅ-MM-DD)"),
      ({"payment_date": "2026-07-25\n"}, "payment_date", "Expected YYYY-MM-DD date format", "Ogiltigt datum (ÅÅÅÅ-MM-DD)"),
      ({"payment_date": None}, "payment_date", "Expected YYYY-MM-DD date format", "Ogiltigt datum (ÅÅÅÅ-MM-DD)"),
      ({"voucher_series": "LL"}, "voucher_series", "Verifikationsserie måste vara en bokstav A-Z", "Verifikationsserie måste vara en bokstav A-Z"),
      ({"voucher_series": "l"}, "voucher_series", "Verifikationsserie måste vara en bokstav A-Z", "Verifikationsserie måste vara en bokstav A-Z"),
      ({"voucher_series": "L\n"}, "voucher_series", "Verifikationsserie måste vara en bokstav A-Z", "Verifikationsserie måste vara en bokstav A-Z"),
      ({"voucher_series": None}, "voucher_series", "Verifikationsserie måste vara en bokstav A-Z", "Verifikationsserie måste vara en bokstav A-Z"),
      ({"notes": "x" * 2001}, "notes", "Max 2000 tecken", "Anteckningen får vara högst 2000 tecken"),
      # 1001 astral characters are 2002 UTF-16 units: over the limit as JS counts length.
      ({"notes": "😀" * 1001}, "notes", "Max 2000 tecken", "Anteckningen får vara högst 2000 tecken"),
      ({"notes": 5}, "notes", "Max 2000 tecken", "Anteckningen får vara högst 2000 tecken"),
    ],
  )
  async def test_refuses_a_field_the_v1_schema_refuses_before_reading_the_run(
    self, session: AsyncSession, company: UUID, patch: dict[str, Any], field: str, message: str, message_sv: str
  ) -> None:
    result = await update(session, company, UNKNOWN, patch)
    assert result == {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": field, "message": message, "message_sv": message_sv}}

  async def test_answers_an_empty_patch_with_the_run_unchanged_and_writes_nothing(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await draft_run(session, user, company)
    await refuse(session, "salary_runs", "BEFORE UPDATE")
    result = await update_draft_salary_run(session, company_id=company, salary_run_id=str(run_id), patch={"other": 1})
    assert result["ok"] is True
    assert result["data"]["row"] == {
      "id": str(run_id),
      "status": "draft",
      "period_year": 2026,
      "period_month": 7,
      "payment_date": "2026-07-25",
      "voucher_series": "L",
      "notes": "Juli",
    }
    assert (await row(session, "salary_run_employees", sre))["calculation_breakdown"] is not None

  async def test_accepts_null_notes_and_a_2000_unit_note(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _ = await draft_run(session, user, company)
    assert (await update(session, company, run_id, {"notes": None}))["data"]["notes"] is None
    assert (await update(session, company, run_id, {"notes": "😀" * 1000}))["ok"] is True


@pytest.mark.asyncio
class TestGates:
  async def test_answers_salary_run_not_found_for_another_companys_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _ = await draft_run(session, user, company)
    other = await make_company(session, user)
    assert await update(session, other, run_id, {"notes": "x"}) == {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}

  async def test_answers_internal_error_for_a_malformed_run_id(self, session: AsyncSession, company: UUID) -> None:
    result = await update(session, company, "not-a-uuid", {"notes": "x"})
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")
    assert "uuid" in result["details"]["message"]

  async def test_refuses_a_run_past_draft_with_its_status(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await draft_run(session, user, company, status="review")
    result = await update(session, company, run_id, {"payment_date": "2026-08-25"})
    assert result == {"ok": False, "code": "SALARY_RUN_PATCH_NOT_DRAFT", "details": {"current_status": "review"}}
    assert (await row(session, "salary_runs", run_id))["payment_date"] == date(2026, 7, 25)
    assert (await row(session, "salary_run_employees", sre))["calculation_breakdown"] is not None

  async def test_answers_the_race_when_the_run_left_draft_between_the_read_and_the_write(
    self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # The pre-flight read saw a draft; a concurrent :calculate moved the run to review before the write.
    run_id, sre = await draft_run(session, user, company, status="review")
    original = update_run.select_rows

    async def read_before_calculate(*args: Any, **kwargs: Any) -> Any:
      found = await original(*args, **kwargs)
      found.rows[0] = {**found.rows[0], "status": "draft"}
      return found

    monkeypatch.setattr(update_run, "select_rows", read_before_calculate)
    result = await update(session, company, run_id, {"notes": "x"})
    assert result == {"ok": False, "code": "SALARY_RUN_PATCH_NOT_DRAFT", "details": {"reason": "race"}}
    assert (await row(session, "salary_runs", run_id))["payment_date"] == date(2026, 7, 25)
    assert (await row(session, "salary_run_employees", sre))["calculation_breakdown"] is not None

  async def test_answers_internal_error_when_the_database_refuses_the_write(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _ = await draft_run(session, user, company)
    await refuse(session, "salary_runs", "BEFORE UPDATE")
    assert await update(session, company, run_id, {"notes": "x"}) == {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": "boom"}}


@pytest.mark.asyncio
class TestDryRun:
  async def test_answers_the_merged_row_without_writing(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await draft_run(session, user, company)
    result = await update(session, company, run_id, {"payment_date": "2026-08-05", "notes": None}, dry_run=True)
    assert result == {
      "ok": True,
      "data": {
        "salary_run_id": str(run_id),
        "period_year": 2026,
        "period_month": 7,
        "status": "draft",
        "previous": {"payment_date": "2026-07-25", "voucher_series": "L", "notes": "Juli"},
        "payment_date": "2026-08-05",
        "voucher_series": "L",
        "notes": None,
        "changes": {"payment_date": "2026-08-05", "notes": None},
      },
    }
    stored = await row(session, "salary_runs", run_id)
    assert (stored["payment_date"], stored["notes"]) == (date(2026, 7, 25), "Juli")
    assert (await row(session, "salary_run_employees", sre))["calculation_breakdown"] is not None


@pytest.mark.asyncio
class TestWrite:
  async def test_writes_the_header_and_clears_the_calculation_when_the_payment_date_moves(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await draft_run(session, user, company)
    # Lön i efterskott: the payment date may leave the period month.
    result = await update(session, company, run_id, {"payment_date": "2026-08-05", "voucher_series": "M"})
    assert result == {
      "ok": True,
      "data": {
        "salary_run_id": str(run_id),
        "period_year": 2026,
        "period_month": 7,
        "status": "draft",
        "previous": {"payment_date": "2026-07-25", "voucher_series": "L", "notes": "Juli"},
        "payment_date": "2026-08-05",
        "voucher_series": "M",
        "notes": "Juli",
        "changes": {"payment_date": "2026-08-05", "voucher_series": "M"},
      },
    }
    stored = await row(session, "salary_runs", run_id)
    assert (stored["payment_date"], stored["voucher_series"]) == (date(2026, 8, 5), "M")
    assert (await row(session, "salary_run_employees", sre))["calculation_breakdown"] is None

  async def test_clears_the_calculation_on_a_supplied_but_unchanged_payment_date(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await draft_run(session, user, company)
    assert (await update(session, company, run_id, {"payment_date": "2026-07-25"}))["ok"] is True
    assert (await row(session, "salary_run_employees", sre))["calculation_breakdown"] is None

  async def test_keeps_the_calculation_when_no_payment_date_is_supplied(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await draft_run(session, user, company)
    assert (await update(session, company, run_id, {"notes": "Ny"}))["data"]["notes"] == "Ny"
    assert (await row(session, "salary_run_employees", sre))["calculation_breakdown"] is not None

  async def test_writes_nothing_when_the_calculation_could_not_be_cleared(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _ = await draft_run(session, user, company)
    await refuse(session, "salary_run_employees", "BEFORE UPDATE", message="clear refused")
    result = await update(session, company, run_id, {"payment_date": "2026-08-05"})
    assert result == {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": "clear refused"}}
    assert (await row(session, "salary_runs", run_id))["payment_date"] == date(2026, 7, 25)

  async def test_answers_internal_error_for_a_date_the_database_cannot_read(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _ = await draft_run(session, user, company)
    result = await update(session, company, run_id, {"payment_date": "2026-02-31"})
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")


@pytest.mark.asyncio
class TestRow:
  async def test_reads_and_returns_the_callers_columns_as_the_row(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, _ = await draft_run(session, user, company)
    header = ["id", "status", "period_year", "period_month", "payment_date", "voucher_series", "notes"]

    async def answered(columns: str | None) -> dict[str, Any]:
      result = await update_draft_salary_run(session, company_id=company, salary_run_id=str(run_id), patch={"notes": "Julbonus"}, columns=columns)
      assert result["ok"] is True
      assert result["data"]["row"]["notes"] == "Julbonus"
      return result["data"]["row"]

    assert list(await answered(None)) == header
    assert list(await answered("total_gross, created_at")) == [*header, "total_gross", "created_at"]
    assert (await answered("*"))["company_id"] == str(company)
