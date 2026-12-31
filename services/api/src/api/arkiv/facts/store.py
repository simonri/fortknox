"""Arkiv facts out of company_facts (port of src/lib/arkiv/facts/store.ts, listLiveFacts and revertFact; the rest is
arkiv.api.02's). A revert goes through revert_company_fact, so supersession is atomic and the guard trigger keeps history
intact."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.common.db_error import db_error
from api.companies.facts import revert_company_fact

type FactSubjectKind = Literal["company", "agreement", "party"]


async def list_live_facts(
  session: AsyncSession, company_id: UUID | str, subject_kind: FactSubjectKind, subject_id: str, as_of: str | None = None
) -> list[dict[str, Any]]:
  """Live facts of a subject: believed now, not deprecated, confirmed; with `as_of`, valid on that day."""
  found = await repository.live_facts(session, company_id, subject_kind, subject_id, as_of)
  if found.error is not None:
    raise db_error(found.error, "facts fetch failed")
  return found.rows


async def revert_fact(session: AsyncSession, fact_id: UUID, reason: str) -> UUID | None:
  """Deprecates a fact with a reason and reinstates what it superseded; returns the reinstated fact id, if any."""
  try:
    async with session.begin_nested():
      return await revert_company_fact(session, fact_id, reason)
  except Exception as err:
    raise RuntimeError(f"fact revert failed: {err}") from err
