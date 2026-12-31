"""Port of tests/pg/check-email-exists.pg.test.ts: the check_email_exists RPC (migration 20260804140000), now
api.mail.service.check_email_exists over `users`. The invite flow asks it whether an invitee already has an account.

The TS also pinned the RPC's presence in the schema and its grants (anon and authenticated denied, or it would be an email
enumeration oracle). There is no SQL function and no end-user database role here (PLAN 4.1 step 4): only the server calls it,
which is the TS's service-role case.
"""

from uuid import UUID

import pytest
from api.mail.service import check_email_exists
from api.tests.fixtures.pg import insert_user
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def seeded_email(user_id: UUID) -> str:
  return f"pg-real-{user_id}@test.invalid"


class TestCheckEmailExists:
  async def test_returns_true_for_an_existing_account(self, session: AsyncSession) -> None:
    assert await check_email_exists(session, seeded_email(await insert_user(session))) is True

  async def test_matches_case_insensitively_on_both_sides(self, session: AsyncSession) -> None:
    email = seeded_email(await insert_user(session))
    assert await check_email_exists(session, email.upper()) is True

  async def test_returns_false_for_an_unknown_email(self, session: AsyncSession) -> None:
    await insert_user(session)
    assert await check_email_exists(session, "nobody-here@test.invalid") is False
