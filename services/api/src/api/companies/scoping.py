"""Scoped reads (PLAN 4.2), tenancy's to build. Stub (PLAN 4.10) for the tests that need it before tenancy lands.

Accounted's RLS (`company_id IN (SELECT public.user_company_ids())`) limited every query of a signed-in user to their
own companies. Fortknox has no RLS: a `do_orm_execute` hook adds `with_loader_criteria(CompanyScoped, company_id ==
ctx.company_id)` to every ORM SELECT, UPDATE and DELETE. Tenancy replaces this stub with that hook and keeps
`company_scope` (or renames it, updating the needs_stub tests that name it).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


@asynccontextmanager
async def company_scope(session: AsyncSession, user_id: UUID, company_id: UUID) -> AsyncIterator[None]:
  """Run the block's ORM statements as `user_id` scoped to `company_id`: CompanyScoped rows of any other company are
  invisible to SELECT and untouched by UPDATE and DELETE, as RLS made them."""
  raise PortStub("PLAN 4.2: the CompanyScoped do_orm_execute hook (replaces the user_company_ids() RLS policies)")
  yield  # pragma: no cover
