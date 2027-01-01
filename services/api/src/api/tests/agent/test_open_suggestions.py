"""The open suggestions a company is shown, on real rows. Port of src/lib/suggestions/__tests__/list.test.ts (3 cases)."""

from typing import Any
from uuid import uuid4

import pytest
from api.agent.suggestions.list import MAX_OPEN_SUGGESTIONS, list_open_suggestions
from api.models.tenancy import CompanySuggestion
from api.tests.agent.rows import insert_row, pending_operation
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def suggestion(session: AsyncSession, tenant: Seeded, package: str, rank: int, *, state: str = "open", **operation: Any) -> dict[str, str]:
  """A suggested package switch and its staged operation."""
  operation_id = await pending_operation(
    session,
    tenant,
    None,
    **{
      "operation_type": "enable_package",
      "title": f"Slå på {package}?",
      "preview_data": {"package": package, "reason": f"Varför {package}."},
      "params": {"package_id": package, "source": "suggestion"},
      "actor_type": "system",
      **operation,
    },
  )
  key = f"enable_package:{package}"
  suggestion_id = await insert_row(
    session,
    CompanySuggestion.__tablename__,
    company_id=tenant.company_id,
    suggestion_key=key,
    detector="first-employee",
    state=state,
    rank=rank,
    pending_operation_id=operation_id,
  )
  return {"suggestion_id": suggestion_id, "pending_operation_id": operation_id}


async def test_at_most_three_by_rank_each_with_its_pending_operation(session: AsyncSession, tenant: Seeded) -> None:
  await suggestion(session, tenant, "expenses", 10)
  first = await suggestion(session, tenant, "payroll", 90)
  # Answered meanwhile, declined, without its operation, or of a type no suggestion proposes.
  await suggestion(session, tenant, "webshop", 80, status="rejected")
  await suggestion(session, tenant, "mileage", 75, state="declined")
  await suggestion(session, tenant, "timesheets", 72, operation_type="create_customer")
  await insert_row(session, "company_suggestions", company_id=tenant.company_id, suggestion_key="enable_package:gone", detector="x", state="open", rank=95)
  third = await suggestion(session, tenant, "bank", 60, preview_data={}, params={"package_id": 7})
  second = await suggestion(session, tenant, "assets", 70)

  shown = await list_open_suggestions(session, tenant.company_id)
  assert len(shown) == MAX_OPEN_SUGGESTIONS == 3
  assert [s["suggestion_id"] for s in shown] == [s["suggestion_id"] for s in (first, second, third)]
  created_at = shown[0].pop("created_at")
  assert isinstance(created_at, str)
  assert shown[0] == {
    **first,
    "detector": "first-employee",
    "suggestion_key": "enable_package:payroll",
    "operation_type": "enable_package",
    "package_id": "payroll",
    "title": "Slå på payroll?",
    "reason": "Varför payroll.",
  }
  # Only a text is a package id or a reason.
  assert (shown[2]["package_id"], shown[2]["reason"]) == (None, None)
  assert [s["suggestion_key"] for s in await list_open_suggestions(session, tenant.company_id, limit=1)] == ["enable_package:payroll"]


async def test_none_for_a_company_without_any(session: AsyncSession, tenant: Seeded) -> None:
  await suggestion(session, tenant, "payroll", 1)
  assert await list_open_suggestions(session, uuid4()) == []


async def test_none_never_an_error_when_they_cannot_be_read(session: AsyncSession, tenant: Seeded) -> None:
  await suggestion(session, tenant, "payroll", 1)
  async with session.begin_nested() as savepoint:
    await session.execute(text("ALTER TABLE company_suggestions RENAME TO company_suggestions_away"))
    assert await list_open_suggestions(session, tenant.company_id) == []
    await savepoint.rollback()
  # The transaction goes on.
  assert len(await list_open_suggestions(session, tenant.company_id)) == 1
