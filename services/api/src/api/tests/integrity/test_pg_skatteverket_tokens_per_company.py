"""Port of tests/pg/skatteverket-tokens-per-company.pg.test.ts (20260814060000_skatteverket_tokens_per_company):
Skatteverket connections are per (user, company). Neither UNIQUE(user_id) nor UNIQUE(company_id), which together kept a
person from connecting more than one of their companies, may come back.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_token(session: AsyncSession, user_id: UUID, company_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO skatteverket_tokens (user_id, company_id, access_token, refresh_token, expires_at)
      VALUES (:u, :c, 'enc-access', 'enc-refresh', now() + interval '1 hour')
    """),
    {"u": user_id, "c": company_id},
  )


class TestPerCompanyUniqueness:
  async def test_the_same_user_holds_one_connection_per_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await _insert_token(session, a.user_id, a.company_id)
    await _insert_token(session, a.user_id, b.company_id)
    await _insert_token(session, b.user_id, a.company_id)
    rows = await scalar(session, "SELECT count(*) FROM skatteverket_tokens WHERE company_id IN (:a, :b)", a=a.company_id, b=b.company_id)
    assert rows == 3

  async def test_rejects_a_second_row_for_the_same_user_and_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _insert_token(session, seeded.user_id, seeded.company_id)
    async with refused(session, "skatteverket_tokens_user_id_company_id_key"):
      await _insert_token(session, seeded.user_id, seeded.company_id)
