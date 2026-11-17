"""bulk_book_transactions' actor resolution (migration 20260824170000_bulk_book_transactions_service_actor): p_user_id
is honoured only for the service door, as COALESCE(p_user_id, auth.uid()); a signed-in session caller is pinned to
its own user whatever it asserts. Fortknox maps service_role onto any context that is not a signed-in user (api key,
MCP, agent, cron, system, none) (DECISIONS banking.api.02). The resolved actor must be a member of the company, else
BULK_BOOK_UNAUTHORIZED; a member passes on to the next check (an empty selection: BULK_BOOK_NO_TXS).
"""

from uuid import UUID

import pytest
from api.common.db import DBContext, set_session_context
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.transactions.bulk_book import bulk_book_transactions_rpc
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed(session: AsyncSession) -> tuple[UUID, UUID, UUID]:
  member = await insert_user(session)
  outsider = await insert_user(session)
  company = await insert_company(session, member)
  await insert_company_member(session, company, member, "owner")
  return member, outsider, company


async def code(session: AsyncSession, ctx: DBContext, company: UUID, asserted: UUID | None) -> str:
  await set_session_context(session, ctx)
  try:
    result = await bulk_book_transactions_rpc(session, [], None, None, company, asserted)
  finally:
    await set_session_context(session, DBContext())
  return result["code"]


async def test_a_session_caller_is_pinned_to_its_own_user(session: AsyncSession) -> None:
  member, outsider, company = await seed(session)
  # An outsider signed in cannot act as the member by asserting the member's id.
  assert await code(session, DBContext(user_id=outsider, company_id=company, actor_type="user"), company, member) == "BULK_BOOK_UNAUTHORIZED"
  # The member signed in stays the member whatever it asserts.
  assert await code(session, DBContext(user_id=member, company_id=company, actor_type="user"), company, outsider) == "BULK_BOOK_NO_TXS"
  # require_auth's context (a signed-in user, no actor type) is a session caller too.
  assert await code(session, DBContext(user_id=outsider), company, member) == "BULK_BOOK_UNAUTHORIZED"


async def test_the_service_door_honours_the_asserted_user(session: AsyncSession) -> None:
  member, outsider, company = await seed(session)
  # No session user (the SQL's service_role with auth.uid() NULL): the asserted id is the actor.
  assert await code(session, DBContext(), company, member) == "BULK_BOOK_NO_TXS"
  assert await code(session, DBContext(), company, outsider) == "BULK_BOOK_UNAUTHORIZED"
  assert await code(session, DBContext(), company, None) == "BULK_BOOK_UNAUTHORIZED"
  # A backend context that carries a user: the asserted id wins (COALESCE(p_user_id, auth.uid())).
  assert await code(session, DBContext(user_id=outsider, company_id=company, actor_type="api_key"), company, member) == "BULK_BOOK_NO_TXS"
  assert await code(session, DBContext(user_id=member, company_id=company, actor_type="api_key"), company, outsider) == "BULK_BOOK_UNAUTHORIZED"
  # ...and without an asserted id, the context's user.
  assert await code(session, DBContext(user_id=member, company_id=company, actor_type="mcp_oauth"), company, None) == "BULK_BOOK_NO_TXS"
