"""The fiscal year operations run their service (lib/operations/fiscal-periods.ts). Accounted tests them through its v1 doors
(public_api.api.03's fiscal-period-operations.test.ts); what each operation says of itself and accepts is pinned to Accounted in
tests/parity/agent/test_parity_agent_api08_part1.py."""

from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.common.logger import create_logger
from api.common.zod import parse, zod_output
from api.operations import fiscal_periods
from api.operations.fiscal_periods import FISCAL_PERIOD_OPERATIONS
from api.operations.types import Operation, OperationContext, OperationOutcome
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NEXT = {"name": "Räkenskapsår 2027", "period_start": "2027-01-01", "period_end": "2027-12-31"}


@pytest_asyncio.fixture
async def tenant(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def run(session: AsyncSession, tenant: Seeded, operation: Operation, body: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """As a door runs it: the input parsed, then the operation."""
  ctx = OperationContext(session=session, company_id=tenant.company_id, user_id=tenant.user_id, log=create_logger("test"))
  return await operation.run(ctx, zod_output(parse(operation.input, body)), dry_run=dry_run)


async def change(session: AsyncSession, tenant: Seeded, columns: str) -> dict[str, Any]:
  """The seeded year written to a stored state past the triggers."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text(f"UPDATE fiscal_periods SET {columns} WHERE id = :p"), {"p": tenant.fiscal_period_id})
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  return {"fiscal_period_id": str(tenant.fiscal_period_id)}


async def years(session: AsyncSession, tenant: Seeded) -> list[Any]:
  rows = await session.execute(
    text("SELECT id, name, is_closed, locked_at, closed_externally, previous_period_id FROM fiscal_periods WHERE company_id = :c ORDER BY period_start"),
    {"c": tenant.company_id},
  )
  return list(rows)


async def test_create_chains_the_next_year_and_a_dry_run_writes_nothing(session: AsyncSession, tenant: Seeded) -> None:
  preview = await run(session, tenant, fiscal_periods.FISCAL_PERIODS_CREATE, NEXT, dry_run=True)
  assert (preview.ok, preview.dry_run, len(await years(session, tenant))) == (True, True, 1)

  created = await run(session, tenant, fiscal_periods.FISCAL_PERIODS_CREATE, NEXT)
  assert (created.ok, created.created) == (True, True)
  assert [warning["code"] for warning in created.warnings or []] == ["PRIOR_FISCAL_YEAR_STILL_OPEN"]
  year = created.data["fiscal_period"]
  assert set(year) == set(fiscal_periods.FiscalPeriodOutput.model_fields)
  parse(fiscal_periods.CreatedFiscalPeriodOutput, created.data)
  assert (year["name"], year["previous_period_id"], year["closed_externally"]) == ("Räkenskapsår 2027", str(tenant.fiscal_period_id), False)
  assert (await run(session, tenant, fiscal_periods.FISCAL_PERIODS_CREATE, {**NEXT, "period_start": "2028-02-01", "period_end": "2028-12-31"})).code == (
    "FISCAL_PERIOD_NOT_CONTIGUOUS"
  )


async def test_update_changes_only_what_was_sent(session: AsyncSession, tenant: Seeded) -> None:
  body = {"fiscal_period_id": str(tenant.fiscal_period_id), "name": " Första året "}
  assert (await run(session, tenant, fiscal_periods.FISCAL_PERIODS_UPDATE, body, dry_run=True)).dry_run
  assert (await years(session, tenant))[0].name != "Första året"
  updated = await run(session, tenant, fiscal_periods.FISCAL_PERIODS_UPDATE, body)
  parse(fiscal_periods.FiscalPeriodOutput, updated.data)
  assert set(updated.data) == set(fiscal_periods.FiscalPeriodOutput.model_fields)
  assert (updated.data["name"], updated.data["period_end"]) == ("Första året", "2026-12-31")
  redated = await run(session, tenant, fiscal_periods.FISCAL_PERIODS_UPDATE, {"fiscal_period_id": body["fiscal_period_id"], "period_end": "2026-06-30"})
  assert (redated.data["name"], redated.data["period_end"]) == ("Första året", "2026-06-30")
  await change(session, tenant, "locked_at = now()")
  assert (await run(session, tenant, fiscal_periods.FISCAL_PERIODS_UPDATE, body)).code == "FISCAL_PERIOD_UPDATE_LOCKED"


async def test_unlock_and_what_the_approver_sees(session: AsyncSession, tenant: Seeded) -> None:
  body = {"fiscal_period_id": str(tenant.fiscal_period_id)}
  assert (await run(session, tenant, fiscal_periods.FISCAL_PERIODS_UNLOCK, body, dry_run=True)).code == "PERIOD_UNLOCK_NOT_LOCKED"
  await change(session, tenant, "name = '2026', locked_at = '2027-01-15T09:00:00Z'")
  preview = (await run(session, tenant, fiscal_periods.FISCAL_PERIODS_UNLOCK, body, dry_run=True)).preview
  assert (await years(session, tenant))[0].locked_at is not None
  mcp = fiscal_periods.FISCAL_PERIODS_UNLOCK.mcp
  assert mcp is not None
  assert mcp.stage is not None
  assert mcp.stage.preview is not None
  assert mcp.stage.title(body, preview) == "Lås upp period: 2026 (2026-01-01 till 2026-12-31)"
  assert mcp.stage.preview(body, preview)["period_name"] == "2026"

  unlocked = await run(session, tenant, fiscal_periods.FISCAL_PERIODS_UNLOCK, body)
  assert (unlocked.ok, unlocked.data["id"], unlocked.data["locked_at"]) == (True, str(tenant.fiscal_period_id), None)
  assert set(unlocked.data) == set(fiscal_periods.FiscalPeriodOutput.model_fields)


async def test_klarmarkera_and_its_undo(session: AsyncSession, tenant: Seeded) -> None:
  body = await change(session, tenant, "name = '2024', period_start = '2024-01-01', period_end = '2024-12-31'")
  assert (await run(session, tenant, fiscal_periods.FISCAL_PERIODS_REOPEN_EXTERNAL, body)).code == "PERIOD_REOPEN_NOT_CLOSED"
  assert (await run(session, tenant, fiscal_periods.FISCAL_PERIODS_CLOSE_EXTERNAL, body, dry_run=True)).preview["will_close"] is True
  assert (await years(session, tenant))[0].is_closed is False

  closed = await run(session, tenant, fiscal_periods.FISCAL_PERIODS_CLOSE_EXTERNAL, body)
  parse(fiscal_periods.FiscalPeriodOutput, closed.data)
  assert (closed.data["is_closed"], closed.data["closed_externally"], closed.data["locked_at"] is None) == (True, True, False)
  assert (await run(session, tenant, fiscal_periods.FISCAL_PERIODS_REOPEN_EXTERNAL, body, dry_run=True)).preview["will_reopen"] is True

  reopened = await run(session, tenant, fiscal_periods.FISCAL_PERIODS_REOPEN_EXTERNAL, body)
  parse(fiscal_periods.FiscalPeriodOutput, reopened.data)
  assert (reopened.data["is_closed"], reopened.data["closed_externally"], reopened.data["locked_at"]) == (False, False, None)


async def test_delete_removes_an_empty_first_year(session: AsyncSession, tenant: Seeded) -> None:
  body = {"fiscal_period_id": str(tenant.fiscal_period_id)}
  blocked = await run(session, tenant, fiscal_periods.FISCAL_PERIODS_DELETE, body)
  assert (blocked.code, [blocker["code"] for blocker in blocked.details["blockers"]]) == ("FISCAL_PERIOD_DELETE_BLOCKED", ["only_year"])
  await run(session, tenant, fiscal_periods.FISCAL_PERIODS_CREATE, NEXT)
  assert (await run(session, tenant, fiscal_periods.FISCAL_PERIODS_DELETE, body, dry_run=True)).preview["fiscal_period_id"] == str(tenant.fiscal_period_id)
  assert len(await years(session, tenant)) == 2
  deleted = await run(session, tenant, fiscal_periods.FISCAL_PERIODS_DELETE, body)
  parse(fiscal_periods.FiscalPeriodOutput, deleted.data)
  assert deleted.data["id"] == str(tenant.fiscal_period_id)
  assert [(year.name, year.previous_period_id) for year in await years(session, tenant)] == [("Räkenskapsår 2027", None)]


@pytest.mark.parametrize("operation", [op for op in FISCAL_PERIOD_OPERATIONS if op.id != "fiscal-periods.create"], ids=lambda operation: operation.id)
async def test_a_year_that_is_not_the_companys(session: AsyncSession, tenant: Seeded, operation: Operation) -> None:
  elsewhere = await seed_company(session)
  for period in (uuid4(), elsewhere.fiscal_period_id):
    body = {"fiscal_period_id": str(period), **({"name": "x"} if operation.id == "fiscal-periods.update" else {})}
    assert (await run(session, tenant, operation, body)).code == "PERIOD_NOT_FOUND"
