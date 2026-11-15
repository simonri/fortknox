"""Port of tests/pg/skatteverket-audit-system-calls.pg.test.ts: skatteverket_api_audit_log rows for system calls
(no user behind them) are accepted and stay immutable.

Not here: the RLS read case (Fortknox has no RLS; PLAN 4.1 step 4), and the two migration-reset blocker cases,
which call get_company_migration_reset_eligibility (python_service, import_export) and move with its port.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import text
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
