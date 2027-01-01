"""lib/operations/access.ts: the owner/admin gate and the writer gate of an operation. Accounted has no test file of its own for it;
requireCompanyAdmin is also covered through every service that calls it."""

from uuid import UUID

import pytest
from api.common.logger import create_logger
from api.operations.access import require_company_admin, require_company_writer
from api.operations.types import OperationContext
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLES = ["owner", "admin", "member", "viewer", "invoicer", None]


async def member(session: AsyncSession, tenant: Seeded, role: str | None) -> UUID:
  """Someone with this role in the company, or (None) in another company only."""
  user_id = await insert_user(session)
  await insert_company_member(session, tenant.company_id if role else (await seed_company(session)).company_id, user_id, role or "owner")
  return user_id


@pytest.mark.parametrize("role", ROLES)
async def test_only_an_owner_or_admin_of_the_company_passes_the_admin_gate(session: AsyncSession, role: str | None) -> None:
  tenant = await seed_company(session)
  denied = await require_company_admin(session, await member(session, tenant, role), tenant.company_id, "Bara ägare.")
  if role in ("owner", "admin"):
    assert denied is None
    return
  assert denied is not None
  assert (denied.ok, denied.code, denied.message_sv, denied.details) == (False, "FORBIDDEN", "Bara ägare.", {"required_roles": ["owner", "admin"]})


@pytest.mark.parametrize("role", ROLES)
async def test_only_who_keeps_the_books_passes_the_writer_gate(session: AsyncSession, role: str | None) -> None:
  tenant = await seed_company(session)
  ctx = OperationContext(session=session, company_id=tenant.company_id, user_id=await member(session, tenant, role), log=create_logger("test"))
  denied = await require_company_writer(ctx)
  if role in ("owner", "admin", "member"):
    assert denied is None
    return
  assert denied is not None
  assert (denied.ok, denied.code, denied.details) == (False, "FORBIDDEN", {"code": "ROLE_READ_ONLY"})
  assert denied.message_sv
  assert denied.message_en
