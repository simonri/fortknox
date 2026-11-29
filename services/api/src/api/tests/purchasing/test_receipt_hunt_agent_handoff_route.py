"""Port of src/app/api/receipt-hunt/agent-handoff/__tests__/route.test.ts (3): GET /receipt-hunt/agent-handoff.

The TS mocked onboarding's loadConnectedAiClients and agent's countVerifikatMissingDocument; both are owner stubs
here and stay mocked the same way. The service-client argument of the TS becomes the request's session (keys are read
by user), so the third case pins the user and the active company each mock was asked for."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import service as agent_service
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
  seen: dict[str, list[Any]] = {"clients": [], "count": []}

  async def load_clients(_session: Any, user_id: Any) -> list[str]:
    seen["clients"].append(user_id)
    return ["claude", "grok"]

  async def count(_session: Any, company_id: Any) -> int:
    seen["count"].append(company_id)
    return 7

  monkeypatch.setattr(onboarding_service, "load_connected_ai_clients", load_clients)
  monkeypatch.setattr(agent_service, "count_verifikat_missing_document", count)
  return seen


async def test_answers_401_when_not_signed_in(app: FastAPI, calls: dict[str, list[Any]]) -> None:
  assert (await anonymous(app, "GET", "/receipt-hunt/agent-handoff")).status_code == 401
  assert calls["clients"] == []


async def test_returns_the_connected_clients_and_the_missing_underlag_count(client: httpx.AsyncClient, company: UUID, calls: dict[str, list[Any]]) -> None:
  res = await client.get("/receipt-hunt/agent-handoff")
  assert res.status_code == 200
  assert res.json()["data"] == {"clients": ["claude", "grok"], "count": 7}


async def test_reads_keys_by_user_and_counts_for_the_active_company(client: httpx.AsyncClient, company: UUID, user: User, calls: dict[str, list[Any]]) -> None:
  await client.get("/receipt-hunt/agent-handoff")
  assert calls["clients"] == [user.id]
  assert calls["count"] == [company]
