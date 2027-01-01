"""The kontoplan operations run their services (lib/operations/accounts.ts). Accounted tests them through its doors, whose test files
come with the v1 routes and the MCP tools (public_api.api.01, mcp.api.04); what each operation says of itself and accepts is pinned
to Accounted in tests/parity/agent/test_parity_agent_api06.py."""

from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.common.logger import create_logger
from api.common.zod import parse, zod_output
from api.operations import accounts
from api.operations.types import Operation, OperationContext, OperationOutcome
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def tenant(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": seeded.company_id})
  return seeded


async def run(session: AsyncSession, tenant: Seeded, operation: Operation, body: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """As a door runs it: the input parsed, then the operation."""
  ctx = OperationContext(session=session, company_id=tenant.company_id, user_id=tenant.user_id, log=create_logger("test"))
  return await operation.run(ctx, zod_output(parse(operation.input, body)), dry_run=dry_run)


async def chart(session: AsyncSession, tenant: Seeded) -> dict[str, Any]:
  rows = await session.execute(
    text("SELECT account_number, account_name, is_active, default_vat_rate, oss_country FROM chart_of_accounts WHERE company_id = :c"), {"c": tenant.company_id}
  )
  return {row.account_number: row for row in rows}


async def test_create_writes_one_account_and_a_dry_run_none(session: AsyncSession, tenant: Seeded) -> None:
  body = {"account_number": "5410", "account_name": "Verktyg", "default_vat_rate": 0.25}
  preview = await run(session, tenant, accounts.ACCOUNTS_CREATE, body, dry_run=True)
  assert (preview.ok, preview.dry_run, preview.preview["account_name"]) == (True, True, "Verktyg")
  assert await chart(session, tenant) == {}

  created = await run(session, tenant, accounts.ACCOUNTS_CREATE, body)
  assert (created.ok, created.created) == (True, True)
  row = (await chart(session, tenant))["5410"]
  assert (row.account_name, row.is_active, row.default_vat_rate) == ("Verktyg", True, Decimal("0.25"))
  assert (await run(session, tenant, accounts.ACCOUNTS_CREATE, body)).code == "ACCOUNT_EXISTS"


async def test_what_create_answers_fits_its_output(session: AsyncSession, tenant: Seeded) -> None:
  created = await run(session, tenant, accounts.ACCOUNTS_CREATE, {"account_number": "5410"})
  assert set(created.data) == set(accounts.AccountOutput.model_fields)


async def test_update_changes_only_what_was_sent(session: AsyncSession, tenant: Seeded) -> None:
  await run(session, tenant, accounts.ACCOUNTS_CREATE, {"account_number": "5410", "default_vat_rate": 0.25})
  assert (await run(session, tenant, accounts.ACCOUNTS_UPDATE, {"account_number": "5410", "account_name": "Nytt namn"}, dry_run=True)).preview["changes"] == {
    "account_name": "Nytt namn"
  }
  assert (await run(session, tenant, accounts.ACCOUNTS_UPDATE, {"account_number": "5410", "account_name": "Nytt namn", "is_active": False})).ok
  row = (await chart(session, tenant))["5410"]
  assert (row.account_name, row.is_active, row.default_vat_rate) == ("Nytt namn", False, Decimal("0.25"))
  assert (await run(session, tenant, accounts.ACCOUNTS_UPDATE, {"account_number": "5410"})).code == "ACCOUNT_NOTHING_TO_UPDATE"


async def test_delete_removes_an_unused_account(session: AsyncSession, tenant: Seeded) -> None:
  await run(session, tenant, accounts.ACCOUNTS_CREATE, {"account_number": "5410"})
  assert (await run(session, tenant, accounts.ACCOUNTS_DELETE, {"account_number": "5410"}, dry_run=True)).dry_run
  assert "5410" in await chart(session, tenant)
  assert (await run(session, tenant, accounts.ACCOUNTS_DELETE, {"account_number": "5410"})).data == {"deleted": True, "account_number": "5410"}
  assert await chart(session, tenant) == {}


async def test_activate_and_deactivate_in_bulk(session: AsyncSession, tenant: Seeded) -> None:
  activated = await run(session, tenant, accounts.ACCOUNTS_ACTIVATE, {"account_numbers": ["5410", "6570", "9x"]})
  assert (activated.data["activated"], activated.data["unknown"]) == (2, ["9x"])
  deactivated = await run(session, tenant, accounts.ACCOUNTS_DEACTIVATE, {"account_numbers": ["5410"]})
  assert deactivated.data["deactivated"] == 1
  assert {number: row.is_active for number, row in (await chart(session, tenant)).items()} == {"5410": False, "6570": True}


@pytest.mark.parametrize(("sent", "include_used"), [({}, False), ({"include_used": True}, True)])
async def test_deactivate_leaves_used_accounts_unless_asked(
  session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, sent: dict[str, bool], include_used: bool
) -> None:
  seen: list[Any] = []

  async def service(_ctx: Any, *args: Any, dry_run: bool) -> OperationOutcome:
    seen.append((*args, dry_run))
    return OperationOutcome(ok=True, data={})

  monkeypatch.setattr(accounts.coa, "deactivate_accounts", service)
  await run(session, tenant, accounts.ACCOUNTS_DEACTIVATE, {"account_numbers": ["5410"], **sent}, dry_run=True)
  assert seen == [(["5410"], include_used, True)]


async def test_sets_the_country_of_an_oss_account(session: AsyncSession, tenant: Seeded) -> None:
  await run(
    session,
    tenant,
    accounts.ACCOUNTS_CREATE,
    {"account_number": "3107", "account_name": "OSS Tyskland", "account_type": "revenue", "normal_balance": "credit", "default_vat_treatment": "oss"},
  )
  body = {"accounts": [{"account_number": "3107", "country": "DE", "vat_rate": 19}]}
  assert (await run(session, tenant, accounts.ACCOUNTS_OSS_COUNTRIES, body, dry_run=True)).preview["changes"][0]["next"]["oss_country"] == "DE"
  assert (await chart(session, tenant))["3107"].oss_country is None
  assert (await run(session, tenant, accounts.ACCOUNTS_OSS_COUNTRIES, body)).data["updated"] == 1
  assert (await chart(session, tenant))["3107"].oss_country == "DE"
