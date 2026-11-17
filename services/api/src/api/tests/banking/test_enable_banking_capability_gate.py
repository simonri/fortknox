"""Port of src/extensions/general/enable-banking/__tests__/capability-gate.test.ts (1 case, 2 rows): the interactive
bank-sync entry points are gated on CAPABILITY.bank_sync. As in the TS, requireCapability is replaced so the case
controls the entitlement."""

import pytest
from api.companies.capabilities import capability_blocked_response
from api.companies.entitlement_keys import CAPABILITY
from api.models.user import User
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates  # noqa: F401 - the fixture
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GATED = [("POST", "/connect"), ("POST", "/sync")]


class TestEnableBankingPaywallGate:
  @pytest.mark.parametrize(("method", "path"), GATED)
  async def test_returns_403_capability_blocked_when_not_entitled(
    self, method: str, path: str, gates: Gates, session: AsyncSession, company: object, user: User
  ) -> None:
    gates.capability = capability_blocked_response(CAPABILITY.bank_sync)
    ctx, _, _ = make_ctx(session, str(company), user.id)

    response = await route(method, path)(make_request(method, path, {}), ctx)

    assert response.status_code == 403
    body = body_of(response)
    assert body["capability_blocked"] is True
    assert body["capability"] == CAPABILITY.bank_sync
