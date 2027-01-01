"""POST /api/agent/feedback (agent.api.01): a port of src/app/api/agent/__tests__/feedback.test.ts over real rows."""

import json
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import conversations_endpoints
from api.tests.agent.conftest import Calls, colleague, conversation, second_company, set_role
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/agent/feedback"


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> Calls:
  calls = Calls()
  monkeypatch.setattr(conversations_endpoints.event_bus, "emit", calls)
  return calls


def vote(conversation_id: str | None = None, **over: Any) -> dict[str, Any]:
  return {"conversation_id": conversation_id or str(uuid4()), "sentiment": "negative", **over}


async def test_401_when_unauthenticated(anonymous: httpx.AsyncClient, emitted: Calls) -> None:
  assert (await anonymous.post(URL, json=vote())).status_code == 401
  assert emitted.seen == []


@pytest.mark.parametrize("over", [{"sentiment": "furious"}, {"conversation_id": "not-a-uuid"}, {"message_index": -1}, {"message_index": 1.5}])
async def test_400_for_an_invalid_vote(client: httpx.AsyncClient, emitted: Calls, over: dict[str, Any]) -> None:
  assert (await client.post(URL, json=vote(**over))).status_code == 400
  assert emitted.seen == []


async def test_403_for_a_viewer(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, emitted: Calls) -> None:
  row_id = await conversation(session, tenant)
  await set_role(session, tenant, "viewer")
  assert (await client.post(URL, json=vote(row_id))).status_code == 403
  assert emitted.seen == []


async def test_404_on_another_users_another_companys_and_a_missing_conversation(
  client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, emitted: Calls
) -> None:
  theirs = await conversation(session, tenant, user_id=await colleague(session, tenant))
  elsewhere = await conversation(session, tenant, company_id=await second_company(session, tenant))
  for row_id in (theirs, elsewhere, str(uuid4())):
    response = await client.post(URL, json=vote(row_id))
    assert (response.status_code, response.json()["error"]["code"]) == (404, "CONVERSATION_NOT_FOUND")
  assert emitted.seen == []


async def test_emits_agent_feedback_with_actor_type_user(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, emitted: Calls) -> None:
  row_id = await conversation(session, tenant, intent_id="vat.review")
  response = await client.post(URL, json=vote(row_id, sentiment="positive", message_index=4))
  assert (response.status_code, response.json()) == (200, {"data": {"recorded": True}})
  [((event,), _)] = emitted.seen
  assert event.type == "agent.feedback"
  payload = event.payload
  assert (payload.sentiment, payload.actor_type, payload.actor_id) == ("positive", "user", str(tenant.user_id))
  assert (payload.company_id, payload.session_id) == (str(tenant.company_id), row_id)
  assert payload.context == "Chattbetyg på svar i vat.review. (svar #4)"


async def test_never_carries_user_free_text_into_the_telemetry_log(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, emitted: Calls) -> None:
  row_id = await conversation(session, tenant)
  assert (await client.post(URL, json=vote(row_id, comment="Anna Andersson 19850101-1234 fick fel konto"))).status_code == 200
  [((event,), _)] = emitted.seen
  assert event.payload.context == "Chattbetyg på svar i general.help."
  logged = json.dumps(event.payload.model_dump(mode="json"), ensure_ascii=False)
  assert "Anna Andersson" not in logged and "19850101" not in logged
