"""Port of src/lib/salary/__tests__/delete-run.test.ts (6 cases). The queued rows are rows; the locked delete that matches
nothing is a draft with a verifikat attached, and the foreign key refusal is a trigger raising 23503."""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary import delete_run
from api.salary.delete_run import delete_draft_salary_run
from api.tests.salary.conftest import count, insert_run, journal_entry_ids, refuse
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNKNOWN = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


async def delete(session: AsyncSession, company: UUID, run_id: UUID | str, dry_run: bool = False) -> dict[str, Any]:
  return await delete_draft_salary_run(session, company_id=company, salary_run_id=str(run_id), dry_run=dry_run)


async def exists(session: AsyncSession, run_id: UUID) -> bool:
  return await count(session, "SELECT count(*) FROM salary_runs WHERE id = :id", id=run_id) == 1


class TestDeleteDraftSalaryRun:
  async def test_answers_not_found_for_a_missing_run_and_for_another_companys(self, session: AsyncSession, user: User, company: UUID) -> None:
    foreign = await insert_run(session, await make_company(session, user), user.id)
    for run_id in (UNKNOWN, foreign):
      assert await delete(session, company, run_id) == {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}
    assert await exists(session, foreign)

  async def test_refuses_a_run_that_is_not_a_draft_and_never_writes(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="booked")
    assert await delete(session, company, run_id) == {"ok": False, "code": "SALARY_RUN_DELETE_NOT_DRAFT", "details": {"current_status": "booked"}}
    assert await exists(session, run_id)

  async def test_dry_run_stops_after_the_pre_flight(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    assert await delete(session, company, run_id, dry_run=True) == {"ok": True, "data": {"id": str(run_id), "deleted": True}}
    assert await exists(session, run_id)

  async def test_deletes_a_draft_without_a_verifikat(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    assert await delete(session, company, run_id) == {"ok": True, "data": {"id": str(run_id), "deleted": True}}
    assert not await exists(session, run_id)

  @pytest.mark.parametrize("column", ["salary_entry_id", "avgifter_entry_id", "vacation_entry_id"])
  async def test_refuses_a_draft_with_a_verifikat_attached(self, session: AsyncSession, user: User, company: UUID, column: str) -> None:
    run_id = await insert_run(session, company, user.id)
    entry = (await journal_entry_ids(session, user, company, 1))[0]
    await session.execute(text(f"UPDATE salary_runs SET {column} = CAST(:e AS uuid) WHERE id = :id"), {"e": str(entry), "id": run_id})
    assert await delete(session, company, run_id) == {
      "ok": False,
      "code": "SALARY_RUN_DELETE_HAS_JOURNAL_ENTRY",
      "details": {"reason": "fk_non_null_or_status_race"},
    }
    assert await exists(session, run_id)

  async def test_refuses_a_run_that_left_draft_after_the_pre_flight(
    self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="review")
    original = delete_run.attempt

    async def read_before_calculate(session: AsyncSession, sql: str, params: Any = None) -> Any:
      result = await original(session, sql, params)
      if sql.startswith("SELECT"):
        result.rows[0] = {**result.rows[0], "status": "draft"}
      return result

    monkeypatch.setattr(delete_run, "attempt", read_before_calculate)
    assert (await delete(session, company, run_id))["code"] == "SALARY_RUN_DELETE_HAS_JOURNAL_ENTRY"
    assert await exists(session, run_id)

  async def test_returns_the_raw_fk_error_so_each_surface_keeps_its_own_mapping(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    await refuse(session, "salary_runs", "BEFORE DELETE", message="violates foreign key constraint", errcode="23503")
    result = await delete(session, company, run_id)
    assert (result["ok"], result["code"]) == (False, "DB_ERROR")
    assert "violates foreign key constraint" in str(result["error"])
