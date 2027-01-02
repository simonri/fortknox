"""Port of tests/pg/agent-quota-caller-guard.pg.test.ts (4): one person can never spend another's agent budget.

Accounted guarded the RPC, which any signed-in or anonymous browser could call with a user id of its choice. Here the
quota is reached only through the routes, which count the signed-in user, and by server code naming one."""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import chat_endpoints, service
from api.agent.ask import service as ask_service
from api.agent.ask.service import AskResult
from api.settings import settings
from api.tests.agent.conftest import Calls, colleague
from api.tests.fixtures.pg import Seeded, insert_user, scalar
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

QUESTION = {"question": "Hur gick juli?"}


@pytest.fixture(autouse=True)
def model(monkeypatch: pytest.MonkeyPatch, ai_status: Callable[..., Any]) -> None:
  monkeypatch.setattr(ask_service, "answer_assistant_question", Calls(AskResult(answer="Svar", model="qwen3.8")))
  monkeypatch.setattr(chat_endpoints, "get_ai_status", ai_status(configured=True, assistant_available=False))
  monkeypatch.setattr(settings, "ASSISTANT_CHAT_ENABLED", "")


async def spent(session: AsyncSession, user_id: UUID) -> int:
  return await scalar(session, "SELECT COALESCE(sum(count), 0)::int FROM agent_rate_counters WHERE user_id = :u", u=user_id)


async def test_a_signed_in_user_spends_their_own_quota(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  assert (await client.post("/agent/ask", json=QUESTION)).status_code == 200
  assert await spent(session, tenant.user_id) == 2  # One in the minute's window, one in the day's.


async def test_naming_another_user_leaves_their_counters_untouched(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  victim = await colleague(session, tenant)
  named = {"user_id": str(victim), "p_user_id": str(victim)}
  await client.post("/agent/ask", params=named, json={**QUESTION, **named})
  assert await spent(session, victim) == 0
  assert await spent(session, tenant.user_id) == 2


async def test_an_anonymous_caller_is_refused_and_counts_nothing(anonymous: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  assert (await anonymous.post("/agent/ask", params={"user_id": str(tenant.user_id)}, json=QUESTION)).status_code == 401
  assert await scalar(session, "SELECT count(*) FROM agent_rate_counters") == 0


async def test_server_code_may_pass_an_explicit_user(session: AsyncSession) -> None:
  user_id = await insert_user(session)
  assert await service.check_and_increment_agent_quota(session, user_id, 30, 1000) == {"ok": True}
  assert await spent(session, user_id) == 2
