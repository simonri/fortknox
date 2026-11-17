"""Provenance in the W3C PROV shape (port of src/lib/documents/provenance.ts, ported early by documents.api.01): an
agent (a person, or a software version) runs an activity that produces a record. Every stored extraction points at
the activity that produced it."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type ActivityKind = Literal["extract", "review", "derive", "ask"]


@dataclass(frozen=True, slots=True)
class ActivityInput:
  company_id: str | UUID
  document_id: str | UUID | None
  agent_id: str | UUID
  kind: ActivityKind
  outcome: Literal["settled", "review"]
  schema_type: str | None = None
  schema_version: int | None = None
  model_ids: list[str] = field(default_factory=list)
  prompt_sha256: str | None = None
  # Defaults to now, for activities without a run of their own (a person's review).
  started_at: datetime | None = None
  detail: dict[str, Any] = field(default_factory=dict)


async def software_agent(session: AsyncSession, name: str, version: str) -> str:
  """The agent of one software version, created on first use."""
  return await _ensure_agent(
    session,
    insert="INSERT INTO agents (kind, name, version) VALUES ('software', :name, :version) ON CONFLICT (kind, name, version) DO NOTHING",
    select="SELECT id FROM agents WHERE kind = 'software' AND name = :name AND version = :version",
    params={"name": name, "version": version},
  )


async def human_agent(session: AsyncSession, user_id: str | UUID) -> str:
  """The agent of one person, created on first use."""
  return await _ensure_agent(
    session,
    insert="INSERT INTO agents (kind, name, user_id) VALUES ('human', 'person', :user_id) ON CONFLICT (user_id) DO NOTHING",
    select="SELECT id FROM agents WHERE user_id = :user_id",
    params={"user_id": str(user_id)},
  )


async def _ensure_agent(session: AsyncSession, *, insert: str, select: str, params: dict[str, Any]) -> str:
  try:
    async with session.begin_nested():
      await session.execute(text(insert), params)
  except Exception as e:
    raise RuntimeError(f"agent upsert failed: {_message(e)}") from e
  try:
    agent_id = (await session.execute(text(select), params)).scalar_one()
  except Exception as e:
    raise RuntimeError(f"agent read failed: {_message(e)}") from e
  return str(agent_id)


async def record_activity(session: AsyncSession, activity: ActivityInput) -> str:
  ended_at = datetime.now(UTC)
  try:
    async with session.begin_nested():
      activity_id = (
        await session.execute(
          text("""
            INSERT INTO activities
              (company_id, document_id, agent_id, kind, schema_type, schema_version, model_ids, prompt_sha256,
               started_at, ended_at, outcome, detail)
            VALUES
              (:company_id, :document_id, :agent_id, :kind, :schema_type, :schema_version, CAST(:model_ids AS text[]),
               :prompt_sha256, :started_at, :ended_at, :outcome, CAST(:detail AS jsonb))
            RETURNING id
          """),
          {
            "company_id": str(activity.company_id),
            "document_id": str(activity.document_id) if activity.document_id is not None else None,
            "agent_id": str(activity.agent_id),
            "kind": activity.kind,
            "schema_type": activity.schema_type,
            "schema_version": activity.schema_version,
            "model_ids": list(activity.model_ids),
            "prompt_sha256": activity.prompt_sha256,
            "started_at": activity.started_at or ended_at,
            "ended_at": ended_at,
            "outcome": activity.outcome,
            "detail": json.dumps(activity.detail),
          },
        )
      ).scalar_one()
  except Exception as e:
    raise RuntimeError(f"activity insert failed: {_message(e)}") from e
  return str(activity_id)


def _message(e: Exception) -> str:
  orig = getattr(e, "orig", None)
  return str(orig) if orig is not None else str(e)
