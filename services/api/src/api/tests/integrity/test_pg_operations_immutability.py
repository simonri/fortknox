"""Port of src/lib/api/v1/__tests__/operations-immutability.pg.test.ts (ported early, ahead of public_api.api.11, by
the bookkeeping gate): an operations row with a terminal status (succeeded, failed, cancelled) can be neither
updated nor deleted; queued and running rows stay open to the ordinary transitions and to clean-up deletes.
"""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_operation(
  session: AsyncSession, seeded: Seeded, status: str, result: dict[str, Any] | None = None, error: dict[str, Any] | None = None
) -> UUID:
  op_id = uuid4()
  terminal = status in ("succeeded", "failed", "cancelled")
  await session.execute(
    text("""
      INSERT INTO operations (id, company_id, user_id, operation_type, status, started_at, completed_at, result, error)
      VALUES (:id, :c, :u, 'test.op', :status, now(), CASE WHEN :terminal THEN now() END,
              CAST(:result AS jsonb), CAST(:error AS jsonb))
    """),
    {
      "id": op_id,
      "c": seeded.company_id,
      "u": seeded.user_id,
      "status": status,
      "terminal": terminal,
      "result": json.dumps(result) if result else None,
      "error": json.dumps(error) if error else None,
    },
  )
  return op_id


async def _execute(session: AsyncSession, sql: str, op_id: UUID) -> int:
  return (await session.execute(text(sql), {"id": op_id})).rowcount  # type: ignore[attr-defined]


class TestTerminalOperationsAreImmutable:
  async def test_allows_update_that_transitions_running_to_succeeded(self, session: AsyncSession) -> None:
    op_id = await _insert_operation(session, await seed_company(session), "running")
    sql = """UPDATE operations SET status = 'succeeded', completed_at = now(), result = '{"ok": true}'::jsonb WHERE id = :id"""
    assert await _execute(session, sql, op_id) == 1

  async def test_allows_update_that_transitions_queued_to_running(self, session: AsyncSession) -> None:
    op_id = await _insert_operation(session, await seed_company(session), "queued")
    assert await _execute(session, "UPDATE operations SET status = 'running', started_at = now() WHERE id = :id", op_id) == 1

  async def test_rejects_update_of_result_on_a_succeeded_row(self, session: AsyncSession) -> None:
    op_id = await _insert_operation(session, await seed_company(session), "succeeded", result={"ok": True})
    async with refused(session, r"(?i)terminal status \(succeeded\) is immutable"):
      await _execute(session, """UPDATE operations SET result = '{"tampered": true}'::jsonb WHERE id = :id""", op_id)

  async def test_rejects_update_of_status_on_a_failed_row(self, session: AsyncSession) -> None:
    op_id = await _insert_operation(session, await seed_company(session), "failed", error={"code": "X"})
    async with refused(session, r"(?i)terminal status \(failed\) is immutable"):
      await _execute(session, "UPDATE operations SET status = 'running' WHERE id = :id", op_id)

  async def test_rejects_update_of_error_on_a_cancelled_row(self, session: AsyncSession) -> None:
    op_id = await _insert_operation(session, await seed_company(session), "cancelled")
    async with refused(session, r"(?i)terminal status \(cancelled\) is immutable"):
      await _execute(session, """UPDATE operations SET error = '{"code": "REWRITTEN"}'::jsonb WHERE id = :id""", op_id)

  async def test_rejects_delete_on_a_succeeded_row(self, session: AsyncSession) -> None:
    op_id = await _insert_operation(session, await seed_company(session), "succeeded", result={"ok": True})
    async with refused(session, r"(?i)terminal status \(succeeded\) cannot be deleted"):
      await _execute(session, "DELETE FROM operations WHERE id = :id", op_id)

  async def test_rejects_delete_on_a_failed_row(self, session: AsyncSession) -> None:
    op_id = await _insert_operation(session, await seed_company(session), "failed", error={"code": "X"})
    async with refused(session, r"(?i)terminal status \(failed\) cannot be deleted"):
      await _execute(session, "DELETE FROM operations WHERE id = :id", op_id)

  async def test_allows_delete_on_a_queued_row(self, session: AsyncSession) -> None:
    op_id = await _insert_operation(session, await seed_company(session), "queued")
    assert await _execute(session, "DELETE FROM operations WHERE id = :id", op_id) == 1

  async def test_allows_delete_on_a_running_row(self, session: AsyncSession) -> None:
    op_id = await _insert_operation(session, await seed_company(session), "running")
    assert await _execute(session, "DELETE FROM operations WHERE id = :id", op_id) == 1
