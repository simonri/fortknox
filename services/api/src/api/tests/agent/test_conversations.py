"""The assistant's conversations (agent.api.01): ports of src/app/api/agent/__tests__/conversations.test.ts,
conversations/__tests__/detail-staged.test.ts and conversations/[id]/__tests__/{get-staged-operations,reject-pending}.test.ts,
over real rows. get-staged-operations' case of a missing operation_number column has no counterpart: the migration always has it."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import conversations_endpoints, repository
from api.tests.agent.conftest import Calls, colleague, conversation, insert_row, leave_company, pending_operation, scalars, second_company, set_role
from api.tests.fixtures.pg import Seeded
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LIST = "/agent/conversations"


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


async def status_of(session: AsyncSession, operation_id: str) -> str:
  return (await scalars(session, "SELECT status FROM pending_operations WHERE id = CAST(:id AS uuid)", id=operation_id))[0]


class TestUnauthenticated:
  @pytest.mark.parametrize(("method", "path"), [("GET", ""), ("GET", "/{id}"), ("PATCH", "/{id}"), ("POST", "/{id}/reject-pending")])
  async def test_401(self, anonymous: httpx.AsyncClient, method: str, path: str) -> None:
    assert (await anonymous.request(method, LIST + path.format(id=uuid4()))).status_code == 401


class TestList:
  async def ids(self, client: httpx.AsyncClient, **params: Any) -> list[str]:
    response = await client.get(LIST, params=params)
    assert response.status_code == 200
    return [row["id"] for row in response.json()["data"]]

  @pytest.mark.parametrize("params", [{"limit": "abc"}, {"limit": "0"}, {"limit": "201"}, {"archived": "yes"}, {"intent": ""}])
  async def test_returns_400_for_an_invalid_query(self, client: httpx.AsyncClient, params: dict[str, str]) -> None:
    assert (await client.get(LIST, params=params)).status_code == 400

  async def test_filters_the_list_by_both_the_company_and_the_calling_user(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    mine = await conversation(session, tenant, title="Min konversation")
    await conversation(session, tenant, user_id=await colleague(session, tenant))
    await conversation(session, tenant, company_id=await second_company(session, tenant))
    body = (await client.get(LIST)).json()["data"]
    assert [row["id"] for row in body] == [mine]
    assert set(body[0]) == {"id", "intent_id", "context_ref", "title", "pinned", "archived", "last_message_at", "last_message_preview", "created_at"}

  async def test_pinned_first_then_the_latest_message(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    now = datetime(2026, 7, 1, tzinfo=UTC)
    old = await conversation(session, tenant, last_message_at=now - timedelta(days=2))
    new = await conversation(session, tenant, last_message_at=now)
    pinned = await conversation(session, tenant, last_message_at=now - timedelta(days=9), pinned=True)
    assert await self.ids(client) == [pinned, new, old]
    assert await self.ids(client, pinned="true") == [pinned]
    assert await self.ids(client, limit=2) == [pinned, new]

  async def test_archived_intent_and_search(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    vat = await conversation(session, tenant, intent_id="vat.review", title="Moms 100% juni", context_ref="report:vat")
    other = await conversation(session, tenant, title="Moms 1000 juni")
    archived = await conversation(session, tenant, archived=True)
    assert await self.ids(client, archived="true") == [archived]
    assert await self.ids(client, intent="vat.review") == [vat]
    assert await self.ids(client, q=" 100% ") == [vat]
    assert await self.ids(client, q="REPORT:") == [vat]
    assert sorted(await self.ids(client, q="moms")) == sorted([vat, other])


class TestDetail:
  async def test_404_when_the_conversation_is_not_the_callers(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    theirs = await conversation(session, tenant, user_id=await colleague(session, tenant))
    for row_id in (theirs, str(uuid4()), "conv-1"):
      response = await client.get(f"{LIST}/{row_id}")
      assert response.status_code == 404
      assert response.json() == {
        "error": {"code": "CONVERSATION_NOT_FOUND", "message": "Konversationen hittades inte.", "message_en": "Conversation not found."}
      }

  async def test_404_when_the_caller_has_left_the_company(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    elsewhere = await second_company(session, tenant)
    row_id = await conversation(session, tenant, company_id=elsewhere)
    assert (await client.get(f"{LIST}/{row_id}")).status_code == 200
    await leave_company(session, tenant, elsewhere)
    assert (await client.get(f"{LIST}/{row_id}")).status_code == 404

  async def test_returns_the_messages_and_the_unanswered_proposals_with_their_number(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    row_id = await conversation(session, tenant)
    at = datetime(2026, 7, 1, tzinfo=UTC)
    await insert_row(session, "agent_messages", conversation_id=row_id, role="assistant", content=[{"type": "text", "text": "Svar"}], created_at=at)
    await insert_row(session, "agent_messages", conversation_id=row_id, role="user", content=[{"type": "text", "text": "Hej"}], created_at=at - timedelta(1))
    op = await pending_operation(session, tenant, row_id)
    await pending_operation(session, tenant, row_id, status="rejected")
    await pending_operation(session, tenant, str(uuid4()))
    await pending_operation(session, tenant, None)

    response = await client.get(f"{LIST}/{row_id}")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["conversation"]["id"] == row_id
    assert (data["conversation"]["company_id"], data["conversation"]["user_id"]) == (str(tenant.company_id), str(tenant.user_id))
    assert [m["content"][0]["text"] for m in data["messages"]] == ["Hej", "Svar"]
    [staged] = data["staged_operations"]
    number = (await scalars(session, "SELECT operation_number FROM pending_operations WHERE id = CAST(:id AS uuid)", id=op))[0]
    assert isinstance(number, int)
    assert {k: v for k, v in staged.items() if k != "created_at"} == {
      "id": op,
      "operation_number": number,
      "operation_type": "categorize_transaction",
      "title": "Kategorisera: Exempel AB",
      "risk_level": "low",
      "preview_data": {},
      "params": {},
    }

  async def test_returns_an_empty_list_rather_than_failing_when_nothing_is_staged(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    data = (await client.get(f"{LIST}/{await conversation(session, tenant)}")).json()["data"]
    assert data["messages"] == [] and data["staged_operations"] == []

  async def test_a_failed_read_of_the_proposals_fails_loudly(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    row_id = await conversation(session, tenant)

    class Timeout(Exception):
      sqlstate = "57014"

    failure = Calls(DBAPIError("SELECT", {}, Timeout("canceling statement due to statement timeout")))
    monkeypatch.setattr(repository, "staged_operations", failure)
    # A statement timeout is answered as a transient failure, and not retried here.
    assert (await client.get(f"{LIST}/{row_id}")).status_code == 503
    assert len(failure.seen) == 1


class TestUpdate:
  @pytest.mark.parametrize("body", [{}, {"pinned": None, "title": None}])
  async def test_400_when_the_body_has_nothing_to_update(self, client: httpx.AsyncClient, body: dict[str, Any]) -> None:
    response = await client.patch(f"{LIST}/{uuid4()}", json=body)
    assert response.status_code == 400
    assert response.json() == {"error": {"code": "NOTHING_TO_UPDATE", "message": "Inget att uppdatera.", "message_en": "Nothing to update."}}

  @pytest.mark.parametrize("body", [{"title": ""}, {"title": "x" * 201}, {"pinned": "true"}])
  async def test_400_for_an_invalid_body(self, client: httpx.AsyncClient, body: dict[str, Any]) -> None:
    assert (await client.patch(f"{LIST}/{uuid4()}", json=body)).status_code == 400

  async def test_404_when_it_is_not_the_callers(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    theirs = await conversation(session, tenant, user_id=await colleague(session, tenant))
    assert (await client.patch(f"{LIST}/{theirs}", json={"pinned": True})).status_code == 404
    assert await scalars(session, "SELECT pinned FROM agent_conversations WHERE id = CAST(:id AS uuid)", id=theirs) == [False]

  async def test_updates_pin_state_and_title_of_an_owned_conversation(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    row_id = await conversation(session, tenant)
    op = await pending_operation(session, tenant, row_id)
    data = (await client.patch(f"{LIST}/{row_id}", json={"pinned": True, "title": "Nytt"})).json()["data"]
    assert (data["id"], data["pinned"], data["archived"], data["title"]) == (row_id, True, False, "Nytt")
    assert "company_id" not in data
    data = (await client.patch(f"{LIST}/{row_id}", json={"pinned": False})).json()["data"]
    assert (data["pinned"], data["title"]) == (False, "Nytt")
    assert await status_of(session, op) == "pending"

  async def test_archiving_rejects_the_proposals_nobody_answered(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    row_id = await conversation(session, tenant)
    op, other = await pending_operation(session, tenant, row_id), await pending_operation(session, tenant, str(uuid4()))
    assert (await client.patch(f"{LIST}/{row_id}", json={"archived": True})).json()["data"]["archived"] is True
    assert (await status_of(session, op), await status_of(session, other)) == ("rejected", "pending")

  async def test_a_failed_reject_does_not_fail_the_archive(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(conversations_endpoints, "reject_pending_for_conversation", Calls(DBAPIError("UPDATE", {}, Exception("boom"))))
    row_id = await conversation(session, tenant)
    assert (await client.patch(f"{LIST}/{row_id}", json={"archived": True})).status_code == 200
    assert await scalars(session, "SELECT archived FROM agent_conversations WHERE id = CAST(:id AS uuid)", id=row_id) == [True]


class TestRejectPending:
  async def test_404_when_it_is_not_the_callers_or_the_caller_has_left(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    theirs = await conversation(session, tenant, user_id=await colleague(session, tenant))
    op = await pending_operation(session, tenant, theirs)
    left = await conversation(session, tenant, company_id=await second_company(session, tenant, role=None))
    for row_id in (theirs, left, "conv-1"):
      assert (await client.post(f"{LIST}/{row_id}/reject-pending")).status_code == 404
    assert await status_of(session, op) == "pending"

  async def test_clears_the_conversations_pending_proposals_and_returns_the_count(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    row_id = await conversation(session, tenant)
    ops = [await pending_operation(session, tenant, row_id) for _ in range(3)]
    untouched = await pending_operation(session, tenant, None)
    response = await client.post(f"{LIST}/{row_id}/reject-pending")
    assert (response.status_code, response.json()) == (200, {"data": {"cleared": 3}})
    assert [await status_of(session, op) for op in ops] == ["rejected"] * 3
    assert await status_of(session, untouched) == "pending"
    assert (await client.post(f"{LIST}/{row_id}/reject-pending")).json() == {"data": {"cleared": 0}}

  async def test_a_viewer_clears_nothing(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    """pending_operations_update let no viewer through, and a filtered UPDATE is no error."""
    row_id = await conversation(session, tenant)
    op = await pending_operation(session, tenant, row_id)
    await set_role(session, tenant, "viewer")
    assert (await client.post(f"{LIST}/{row_id}/reject-pending")).json() == {"data": {"cleared": 0}}
    assert await status_of(session, op) == "pending"
