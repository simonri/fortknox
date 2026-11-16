"""Ports of two auth-table pg tests.

tests/pg/bankid-consumed-sessions.pg.test.ts (migration 20260815120000): bankid_consumed_sessions is the single-use
guard for a BankID identification, so two tabs that both see `status: complete` cannot both sign in. Dropped under
PLAN 4.1 step 4: 'has RLS on with no policies, so authenticated users see nothing' (no RLS and no roles; the table is
reached only by the API's BankID handlers, never by a user's query).

tests/pg/oauth-used-codes-lockdown.pg.test.ts (migration 20260602145425): the privileged connection still reads
oauth_used_codes. Dropped under PLAN 4.1 step 4: the three 'denies SELECT/INSERT to the anon/authenticated role'
cases (those roles and their grants do not exist; the API is the only database client).
"""

from datetime import datetime
from uuid import uuid4

import pytest
from api.tests.fixtures.pg import refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONSUME = text("INSERT INTO bankid_consumed_sessions (session_id) VALUES (:s)")


class TestBankidConsumedSessions:
  async def test_lets_exactly_one_claim_win_for_a_given_session_id(self, session: AsyncSession) -> None:
    session_id = f"sess-{uuid4()}"
    await session.execute(CONSUME, {"s": session_id})

    async with refused(session) as refusal:
      await session.execute(CONSUME, {"s": session_id})
    assert refusal.sqlstate == "23505"

  async def test_does_not_collide_across_different_sessions(self, session: AsyncSession) -> None:
    a, b = f"sess-{uuid4()}", f"sess-{uuid4()}"
    await session.execute(text("INSERT INTO bankid_consumed_sessions (session_id) VALUES (:a), (:b)"), {"a": a, "b": b})

    assert await scalar(session, "SELECT count(*)::int FROM bankid_consumed_sessions WHERE session_id IN (:a, :b)", a=a, b=b) == 2

  async def test_stamps_consumed_at_so_spent_sessions_can_be_aged_out(self, session: AsyncSession) -> None:
    session_id = f"sess-{uuid4()}"
    await session.execute(CONSUME, {"s": session_id})

    consumed_at = await scalar(session, "SELECT consumed_at FROM bankid_consumed_sessions WHERE session_id = :s", s=session_id)
    assert isinstance(consumed_at, datetime)


class TestOauthUsedCodesLockdown:
  async def test_still_allows_the_privileged_connection_to_read(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT count(*)::int FROM oauth_used_codes") >= 0
