"""Port of src/lib/agent-skills/community.ts: community items, agent instructions a company shared, reviewed and published as
tier 'community' atoms. The author says what kind of item it is when creating it, and every user may upvote it once
(community_feedback). There is no "fungerar / fungerar inte" score: a "yes, it worked" at the end of a flow is an upvote.
"""

from collections.abc import Sequence
from typing import Annotated, Any, Literal, TypedDict
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service
from api.common.zod import ZBool, ZodModel, ZString, regex

type CommunityKind = Literal["workflow", "rules", "analysis"]


class CommunityMeta(TypedDict):
  """What the catalog tells the page about a community item."""

  kind: CommunityKind
  # The author_handle chosen at submission.
  author: str
  # How many of this author's items are published.
  author_shared: int
  # The author shared from an accounting firm (a byrå team).
  author_verified: bool
  votes: int
  # The current user voted.
  voted: bool
  reviewed_at: str | None
  # Companies that loaded it (mcp.skill_loaded) while event_log keeps skill loads.
  used_by: int | None
  # Industries the author named (vertical ids without the prefix): where the catalogue files it.
  industries: list[str]


class CommunityFeedbackSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  slug: Annotated[ZString, regex(r"^community\/[a-z0-9][a-z0-9-]{0,99}$")]
  vote: ZBool


async def is_live_community_item(session: AsyncSession, slug: str) -> bool:
  """A live, published community item: the only thing that can be rated."""
  if not slug.startswith("community/"):
    return False
  found = await session.execute(
    text("SELECT 1 FROM agent_atom_registry WHERE id = :slug AND tier = 'community' AND is_active AND mcp_exposed AND parent_atom_id IS NULL"),
    {"slug": slug},
  )
  return found.first() is not None


async def record_community_feedback(session: AsyncSession, *, company_id: UUID, user_id: UUID, slug: str, vote: bool) -> dict[str, bool] | None:
  """Saves one person's upvote on a community item (`vote` False takes it back); None when the item is not live. Shared by
  the Agentinstruktioner page route and the MCP feedback tool, so both write the same row. The caller has authorized
  `company_id` for `user_id`."""
  if not await is_live_community_item(session, slug):
    return None
  saved = await session.execute(
    text("""
      INSERT INTO community_feedback (atom_id, company_id, user_id, vote) VALUES (:slug, :company_id, :user_id, :vote)
      ON CONFLICT (atom_id, user_id) DO UPDATE SET company_id = EXCLUDED.company_id, vote = EXCLUDED.vote
      RETURNING vote
    """),
    {"slug": slug, "company_id": company_id, "user_id": user_id, "vote": vote},
  )
  return {"vote": saved.scalar_one()}


async def attach_community_meta(session: AsyncSession, skills: Sequence[dict[str, Any]], user_id: UUID) -> list[dict[str, Any]]:
  """Adds `community` to every tier 'community' item (dicts with slug, tier and reviewedAt): the counts across all companies
  (community_item_stats) and whether the caller voted."""
  if not any(skill["tier"] == "community" for skill in skills):
    return list(skills)
  stats = {row["atom_id"]: row for row in await service.community_item_stats(session)}
  votes = await session.execute(text("SELECT atom_id, vote FROM community_feedback WHERE user_id = :user_id"), {"user_id": user_id})
  mine = {row.atom_id: row.vote for row in votes}

  def with_meta(skill: dict[str, Any]) -> dict[str, Any]:
    if skill["tier"] != "community":
      return skill
    row = stats.get(skill["slug"], {})
    community: CommunityMeta = {
      "kind": row.get("kind") or "workflow",
      "author": row.get("author") or "",
      "author_shared": row.get("author_shared") or 0,
      "author_verified": row.get("author_verified") or False,
      "votes": row.get("votes") or 0,
      "voted": mine.get(skill["slug"], False),
      "reviewed_at": skill.get("reviewedAt"),
      "used_by": row.get("used_by"),
      "industries": row.get("industries") or [],
    }
    return {**skill, "community": community}

  return [with_meta(skill) for skill in skills]
