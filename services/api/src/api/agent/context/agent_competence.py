"""The agent's competence (the knowledge atoms it ships with) and its top learned facts, for the read-only overview on "Vad din
agent vet" (port of src/lib/agent-context/agent-competence.ts). The same reads as GET /agent/skills and GET /agent/memory, so the
two surfaces stay consistent; the editable management is /settings/assistant."""

from typing import Any, Final
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import repository
from api.reconciliation import db

_FACTS_LIMIT: Final = 12


async def build_agent_competence(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """buildAgentCompetence: {atoms, facts, factsActiveTotal}. A horizontal atom is active for every company, a vertical or modifier
  one only when the composer chose it. factsActiveTotal counts past the overview's cap, so the number is honest. A failed read of
  the atoms or the facts raises; a failed count answers the number of facts listed, a failed read of the profile shows its atoms dormant."""
  try:
    async with session.begin_nested():
      atoms = await repository.list_skills(session)
  except SQLAlchemyError as error:
    raise RuntimeError(f"agent skills failed: {error}") from error
  try:
    async with session.begin_nested():
      facts = await repository.list_memory(session, company_id, include_dismissed=False, given=False, kind=None, limit=_FACTS_LIMIT)
  except SQLAlchemyError as error:
    raise RuntimeError(f"agent memory failed: {error}") from error
  total = await db.guarded(session, lambda: repository.count_active_memory(session, company_id), len(facts))
  chosen = await db.guarded(session, lambda: repository.profile_atoms(session, company_id), set())
  return {
    "atoms": [{**atom, "active": atom["tier"] == "horizontal" or atom["id"] in chosen} for atom in atoms],
    "facts": [{key: fact[key] for key in ("id", "kind", "content", "source", "is_pinned")} for fact in facts],
    "factsActiveTotal": total,
  }
