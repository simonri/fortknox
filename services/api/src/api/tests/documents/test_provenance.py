"""Port of src/lib/documents/__tests__/provenance.test.ts (5 cases), against the agents and activities tables."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from api.documents.provenance import ActivityInput, human_agent, record_activity, software_agent
from api.tests.documents.conftest import insert_doc, row, rows
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestAgents:
  async def test_creates_a_software_agent_once_per_name_and_version_and_returns_its_id(self, session: AsyncSession) -> None:
    name = f"arkiv.extract.{uuid4()}"
    first = await software_agent(session, name, "1")
    assert await software_agent(session, name, "1") == first
    assert await rows(session, "SELECT kind, name, version FROM agents WHERE name = :n", n=name) == [{"kind": "software", "name": name, "version": "1"}]
    assert await software_agent(session, name, "2") != first

  async def test_keys_a_persons_agent_on_the_user(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await human_agent(session, seeded.user_id)
    assert await human_agent(session, seeded.user_id) == first
    assert await row(session, "SELECT kind, name, user_id FROM agents WHERE id = :id", id=first) == {
      "kind": "human",
      "name": "person",
      "user_id": seeded.user_id,
    }

  async def test_throws_when_the_agent_cannot_be_written(self, session: AsyncSession) -> None:
    await session.execute(text("ALTER TABLE agents ADD CONSTRAINT test_denied CHECK (name <> 'denied')"))
    with pytest.raises(RuntimeError, match="^agent upsert failed: "):
      await software_agent(session, "denied", "1")


class TestRecordActivity:
  async def test_records_the_run_with_its_start_and_ends_it_now(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    agent = await software_agent(session, "arkiv.extract", "1")
    started = datetime(2026, 9, 15, 8, 0, tzinfo=UTC)
    activity_id = await record_activity(
      session,
      ActivityInput(
        company_id=seeded.company_id, document_id=doc, agent_id=agent, kind="extract", model_ids=["sonnet", "haiku"], started_at=started, outcome="settled"
      ),
    )
    found = await row(session, "SELECT * FROM activities WHERE id = :id", id=activity_id)
    assert found is not None
    assert (found["company_id"], found["kind"], found["model_ids"], found["started_at"], found["schema_type"], found["detail"]) == (
      seeded.company_id,
      "extract",
      ["sonnet", "haiku"],
      started,
      None,
      {},
    )
    assert found["ended_at"] >= found["started_at"]

  async def test_throws_when_the_insert_fails(self, session: AsyncSession, seeded: Seeded) -> None:
    with pytest.raises(RuntimeError, match="^activity insert failed"):
      await record_activity(session, ActivityInput(company_id=seeded.company_id, document_id=None, agent_id=uuid4(), kind="review", outcome="settled"))
