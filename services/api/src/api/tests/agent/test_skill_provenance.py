"""Which skills an agent retrieved (agent.api.03): port of src/lib/agent-skills/__tests__/provenance.test.ts, and the limits it
left untested."""

import json
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from api.agent.skills.provenance import load_skill_provenance, skill_body_hash
from api.events.handlers.event_log import strip_meta_fields
from api.events.types import McpSkillLoaded
from api.tests.agent.conftest import colleague, second_company
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def loaded(
  session: AsyncSession,
  tenant: Seeded,
  slug: str,
  *,
  age: timedelta = timedelta(),
  company_id: UUID | None = None,
  user_id: UUID | None = None,
  actor_id: str = "key",
  session_id: str = "session",
  **over: Any,
) -> None:
  """An mcp.skill_loaded row as the event log stores it."""
  company_id, user_id = company_id or tenant.company_id, user_id or tenant.user_id
  event = McpSkillLoaded(
    company_id=company_id, user_id=user_id, slug=slug, tier="workflow", session_id=session_id, actor_type="api_key", actor_id=actor_id, actor_label=None, **over
  )
  await session.execute(
    text("""
      INSERT INTO event_log (company_id, user_id, event_type, data, created_at)
      VALUES (:company_id, :user_id, 'mcp.skill_loaded', CAST(:data AS jsonb), now() - CAST(:age AS interval))
    """),
    {"company_id": company_id, "user_id": user_id, "data": json.dumps(strip_meta_fields(event.to_wire())), "age": age},
  )


async def test_does_not_invent_evidence_without_a_session(session: AsyncSession, tenant: Seeded) -> None:
  await loaded(session, tenant, "bookkeep")
  for actor_id, session_id in (("key", None), (None, "session"), ("key", "")):
    assert await load_skill_provenance(session, tenant.company_id, tenant.user_id, actor_id=actor_id, session_id=session_id) == {
      "skills_loaded": [],
      "skills_provenance": "no_session",
    }


async def test_reads_durable_evidence_scoped_to_company_user_key_and_session(session: AsyncSession, tenant: Seeded) -> None:
  await loaded(session, tenant, "bookkeep", age=timedelta(hours=1), body_hash=skill_body_hash("new"), version=2)
  await loaded(session, tenant, "bookkeep", age=timedelta(hours=2), body_hash=skill_body_hash("old"))
  await loaded(session, tenant, "tax-planning", age=timedelta(hours=3))
  await loaded(session, tenant, "a-day-ago", age=timedelta(hours=25))
  await loaded(session, tenant, "other-company", company_id=await second_company(session, tenant))
  await loaded(session, tenant, "other-user", user_id=await colleague(session, tenant))
  await loaded(session, tenant, "other-key", actor_id="another")
  await loaded(session, tenant, "other-session", session_id="another")
  result = await load_skill_provenance(session, tenant.company_id, tenant.user_id, actor_id="key", session_id="session")
  assert result.get("skills_loaded") == ["bookkeep", "tax-planning"]
  assert result.get("skills_provenance") == "recent_session"
  latest, without_hash = result.get("skill_retrievals", [])
  assert latest == {"slug": "bookkeep", "retrieved_at": latest["retrieved_at"], "body_hash": skill_body_hash("new"), "version": 2}
  assert without_hash.keys() == {"slug", "retrieved_at"}


async def test_says_when_the_session_loaded_more_than_it_lists(session: AsyncSession, tenant: Seeded) -> None:
  for number in range(101):
    await loaded(session, tenant, f"skill-{number}", age=timedelta(minutes=number))
  result = await load_skill_provenance(session, tenant.company_id, tenant.user_id, actor_id="key", session_id="session")
  assert result.get("skills_loaded") == [f"skill-{number}" for number in range(100)]
  assert result.get("skills_provenance") == "recent_session_truncated"


async def test_a_failed_read_is_unavailable_and_leaves_the_transaction_usable(session: AsyncSession, tenant: Seeded) -> None:
  # A NUL is no Postgres text, so the query itself fails.
  result = await load_skill_provenance(session, tenant.company_id, tenant.user_id, actor_id="key\x00", session_id="session")
  assert result == {"skills_loaded": [], "skills_provenance": "unavailable"}
  assert await session.scalar(text("SELECT 1")) == 1
