"""Port of tests/pg/payment-signers.pg.test.ts: payment_signers, the personnummer a person signs bank payments with
(encrypted), read and written by the server alone.

The one case is split. Its first half runs: the trusted writer (no user context, Accounted's service role) stores and
reads back the encrypted value. Its second half, the anon and authenticated roles refused with permission denied, is
dropped under PLAN 4.1 step 4: Fortknox has no client database roles and no RLS (DECISIONS platform.tests.01).
"""

import pytest
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestPaymentSignersServiceRoleOnly:
  async def test_is_readable_and_writable_by_the_service_role(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    await session.execute(text("INSERT INTO payment_signers (user_id, personal_number_enc) VALUES (:u, 'enc:v1:test')"), {"u": owner.user_id})
    own = (await session.execute(text("SELECT personal_number_enc FROM payment_signers WHERE user_id = :u"), {"u": owner.user_id})).scalars().all()
    assert own == ["enc:v1:test"]
