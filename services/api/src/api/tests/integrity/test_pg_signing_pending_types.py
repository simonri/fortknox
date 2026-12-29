"""Port of tests/pg/signing-pending-types.pg.test.ts: the staged doors of BankID document signing (20261025200100,
lib/operations/signing-requests.ts). Their pending operation types are accepted, and the constraint still refuses a type nobody
declared."""

import pytest
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PROPOSE = "INSERT INTO pending_operations (user_id, company_id, operation_type, title) VALUES (:u, :c, :t, 'pg') RETURNING id"


class TestSigningPendingOperationTypes:
  @pytest.mark.parametrize("operation_type", ["request_signature", "remind_signature"])
  async def test_accepts_the_type(self, session: AsyncSession, operation_type: str) -> None:
    c = await seed_company(session)
    assert await scalar(session, PROPOSE, u=c.user_id, c=c.company_id, t=operation_type)

  async def test_still_refuses_an_undeclared_type_and_keeps_the_types_added_before_it(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    async with refused(session, "pending_operations_operation_type_check"):
      await scalar(session, PROPOSE, u=c.user_id, c=c.company_id, t="sign_on_behalf")
    assert await scalar(session, PROPOSE, u=c.user_id, c=c.company_id, t="merge_customers")
