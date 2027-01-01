"""Which skills an agent retrieved before it staged an operation (port of src/lib/agent-skills/provenance.ts)."""

from hashlib import sha256
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.shared_types import PendingOperationAgentMetadata, PendingOperationAgentMetadataSkillRetrieval
from api.reconciliation import db

_MAX_RETRIEVALS = 100


def skill_body_hash(body: str) -> str:
  return sha256(body.encode()).hexdigest()


async def load_skill_provenance(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, actor_id: str | None, session_id: str | None
) -> PendingOperationAgentMetadata:
  """What the server saw the actor load in its session in the last day, latest first: retrieval evidence, not a claim that an
  AI followed a skill."""
  if not actor_id or not session_id:
    return {"skills_loaded": [], "skills_provenance": "no_session"}
  rows, error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      """
      SELECT data, created_at FROM event_log
       WHERE company_id = :company_id AND user_id = :user_id AND event_type = 'mcp.skill_loaded'
         AND data->>'actorId' = :actor_id AND data->>'sessionId' = :session_id AND created_at >= now() - interval '24 hours'
       ORDER BY created_at DESC LIMIT :limit
      """,
      {"company_id": company_id, "user_id": user_id, "actor_id": actor_id, "session_id": session_id, "limit": _MAX_RETRIEVALS + 1},
    ),
  )
  if error or rows is None:
    return {"skills_loaded": [], "skills_provenance": "unavailable"}
  retrievals: dict[str, PendingOperationAgentMetadataSkillRetrieval] = {}
  for row in rows[:_MAX_RETRIEVALS]:
    event = row["data"]
    slug, body_hash, version = event.get("slug"), event.get("bodyHash"), event.get("version")
    if not isinstance(slug, str) or slug in retrievals:
      continue
    retrieval: PendingOperationAgentMetadataSkillRetrieval = {"slug": slug, "retrieved_at": row["created_at"]}
    if isinstance(body_hash, str):
      retrieval["body_hash"] = body_hash
    if isinstance(version, int) and not isinstance(version, bool):
      retrieval["version"] = version
    retrievals[slug] = retrieval
  return {
    "skills_loaded": list(retrievals),
    "skill_retrievals": list(retrievals.values()),
    "skills_provenance": "recent_session_truncated" if len(rows) > _MAX_RETRIEVALS else "recent_session",
  }
