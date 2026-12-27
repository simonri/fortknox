"""Port of tests/pg/skatteverket-audit-system-calls.pg.test.ts: skatteverket_api_audit_log rows for system calls
(no user behind them) are accepted, stay immutable, are read by the company's members (Accounted's RLS policy is the
company scope here, PLAN 4.2) and count for the migration reset's guard, a stub of import_export.
"""

from typing import Any
from uuid import UUID

import pytest
from api.companies.scoping import company_scope
from api.migration_providers.service import get_company_migration_reset_eligibility
from api.models.skatteverket import SkatteverketApiAuditLog
from api.tests.fixtures.pg import Seeded, as_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_system_call(session: AsyncSession, company_id: UUID, endpoint: str, period: str | None = None) -> tuple[UUID, UUID | None]:
  row = (
    await session.execute(
      text("""
        INSERT INTO skatteverket_api_audit_log (company_id, user_id, endpoint, redovisningsperiod, outcome, response_status)
        VALUES (:c, NULL, :e, :p, 'ok', 200) RETURNING id, user_id
      """),
      {"c": company_id, "e": endpoint, "p": period},
    )
  ).one()
  return row[0], row[1]


async def _reset_blockers(session: AsyncSession, seeded: Seeded) -> list[dict[str, Any]]:
  async with as_user(session, seeded.user_id, seeded.company_id):
    result = await get_company_migration_reset_eligibility(session, seeded.company_id)
  return result["eligibility"]["blockers"]


class TestSystemCallsWithNoUser:
  async def test_accepts_a_row_with_a_null_user_id(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    _, user_id = await _insert_system_call(session, seeded.company_id, "kvittenser", "202606")
    assert user_id is None

  async def test_keeps_a_system_call_row_immutable(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id, _ = await _insert_system_call(session, seeded.company_id, "inlamnat", "202606")
    async with refused(session, "cannot be modified or deleted"):
      await session.execute(text("UPDATE skatteverket_api_audit_log SET outcome = 'skv_error' WHERE id = :id"), {"id": row_id})
    async with refused(session, "cannot be modified or deleted"):
      await session.execute(text("DELETE FROM skatteverket_api_audit_log WHERE id = :id"), {"id": row_id})
    assert await scalar(session, "SELECT outcome FROM skatteverket_api_audit_log WHERE id = :id", id=row_id) == "ok"

  async def test_the_companys_members_read_a_system_call_row_and_nobody_else_does(self, session: AsyncSession) -> None:
    seeded, other = await seed_company(session), await seed_company(session)
    row_id, _ = await _insert_system_call(session, seeded.company_id, "skattekonto/saldo")
    query = select(SkatteverketApiAuditLog.id).where(SkatteverketApiAuditLog.id == row_id)
    async with company_scope(session, seeded.user_id, seeded.company_id):
      assert (await session.scalars(query)).all() == [row_id]
    for company_id in (other.company_id, seeded.company_id):
      async with company_scope(session, other.user_id, company_id):
        assert (await session.scalars(query)).all() == []

  @pytest.mark.needs_stub("api.migration_providers.service.get_company_migration_reset_eligibility")
  @pytest.mark.parametrize("endpoint", ["agi/submit", "declaration/submit"])
  async def test_an_ok_submission_with_no_user_still_blocks_the_migration_reset(self, session: AsyncSession, endpoint: str) -> None:
    seeded = await seed_company(session)
    await _insert_system_call(session, seeded.company_id, endpoint)
    assert {"code": "authority_submission_detected", "count": 1} in await _reset_blockers(session, seeded)

  @pytest.mark.needs_stub("api.migration_providers.service.get_company_migration_reset_eligibility")
  async def test_a_non_guard_label_with_no_user_does_not_block_the_migration_reset(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _insert_system_call(session, seeded.company_id, "kvittenser", "202606")
    assert "authority_submission_detected" not in [blocker["code"] for blocker in await _reset_blockers(session, seeded)]
