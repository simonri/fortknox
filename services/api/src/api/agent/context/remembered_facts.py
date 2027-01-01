"""Port of src/lib/agent-context/remembered-facts.ts: every fact agents were told about a company (agent_memory, written by
gnubok_remember_fact), for the two places an agent reads them: the MCP briefing and the bundle a curated workflow starts with.

All of them, newest first, instead of a ranked top few: a cap only hid facts, and newest first lets a later fact settle an
earlier one. A fact retired by `replaces` (superseded_by set) is left out, by the same rule the memory list a person reads
applies (GET /api/agent/memory?given=true). The character budget only guards an outlier: when the facts pass it, the newest
that fit are kept and `truncated` says so.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_length
from api.companies.attribution import Creator, creator_of, resolve_creators
from api.reconciliation import db

REMEMBERED_FACTS_CHAR_BUDGET: Final = 60_000

# The rows no later fact has replaced. `replaces` points the old row at the new one (superseded_by) and hides it; the pointer
# stays when the row is shown again, so such a row is replaced whether it is hidden or not, and no agent is given it.
NOT_REPLACED_FACTS: Final = "superseded_by IS NULL"
# The facts an agent is given: the ones that are not hidden and that no later fact has replaced.
GIVEN_FACTS: Final = f"is_active AND {NOT_REPLACED_FACTS}"

# The column is a real: read through its text it is the 0.8 that was saved, as PostgREST printed it, not 0.800000011920929.
RELEVANCE_SCORE: Final = "CAST(CAST(relevance_score AS text) AS double precision) AS relevance_score"

# Upper bound on rows read, far above any company today.
_ROW_BOUND: Final = 500


@dataclass(frozen=True, slots=True)
class RememberedFact:
  fact_id: str
  kind: str
  content: str
  relevance_score: Any
  saved_at: str | None
  # conversation, session_sync or onboarding_import; None on older rows and in-app writes.
  origin: str | None
  # MCP client label of the connection that wrote it; None outside MCP.
  client: str | None
  # Who saved it (the person, or the person the agent acted for); None when the row records no one. Never an e-mail.
  created_by: Creator | None


@dataclass(frozen=True, slots=True)
class RememberedFacts:
  facts: list[RememberedFact]
  truncated: bool


async def load_remembered_facts(session: AsyncSession, company_id: UUID | str) -> RememberedFacts:
  """The company's active facts. Raises when the read fails."""
  try:
    async with session.begin_nested():
      rows = await db.rows(
        session,
        f"""
        SELECT id, kind, content, {RELEVANCE_SCORE}, created_at, created_by_user_id, origin, client
          FROM agent_memory WHERE company_id = CAST(:company_id AS uuid) AND {GIVEN_FACTS}
         ORDER BY created_at DESC NULLS LAST LIMIT {_ROW_BOUND}
        """,
        {"company_id": str(company_id)},
      )
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to load agent memory: {error}") from error

  kept: list[dict[str, Any]] = []
  used = 0
  for row in rows:
    used += js_length(row["content"])
    if used > REMEMBERED_FACTS_CHAR_BUDGET:
      break
    kept.append(row)
  creators = await resolve_creators(session, [row["created_by_user_id"] for row in kept])
  facts = [
    RememberedFact(
      fact_id=row["id"],
      kind=row["kind"],
      content=row["content"],
      relevance_score=row["relevance_score"],
      saved_at=row["created_at"],
      origin=row["origin"],
      client=row["client"],
      created_by=creator_of(creators, row["created_by_user_id"]),
    )
    for row in kept
  ]
  return RememberedFacts(facts=facts, truncated=len(kept) < len(rows))


def last_session_sync(facts: Sequence[RememberedFact]) -> str | None:
  """When the AI last offered facts from its own memory (origin session_sync), or None."""
  return max((fact.saved_at for fact in facts if fact.origin == "session_sync" and fact.saved_at), default=None)
