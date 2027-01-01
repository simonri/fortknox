"""How often a company's agents load each skill (port of src/lib/agent-skills/usage.ts)."""

from typing import TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.reconciliation import db

# Skill loads are telemetry: event_log keeps them for 180 days, so the count is "the last half year".
USAGE_WINDOW_DAYS = 180


class SkillUse(TypedDict):
  count: int
  last_at: str


async def load_skill_usage(session: AsyncSession, company_id: UUID) -> dict[str, SkillUse]:
  """The loads (mcp.skill_loaded) keyed by the slug the Skills page knows: the per-client Kvittojakten bodies count as one
  skill. A load is the closest server-side sign that a skill was run."""
  rows = await db.rows(
    session,
    """
    SELECT CASE WHEN data->>'slug' LIKE 'kvittojakten-%' THEN 'kvittojakten' ELSE data->>'slug' END AS slug,
           count(*) AS count, max(created_at) AS last_at
      FROM event_log
     WHERE company_id = :company_id AND event_type = 'mcp.skill_loaded' AND data->>'slug' <> ''
       AND created_at >= now() - make_interval(days => :days)
     GROUP BY 1 ORDER BY min(sequence)
    """,
    {"company_id": company_id, "days": USAGE_WINDOW_DAYS},
  )
  return {row["slug"]: {"count": row["count"], "last_at": row["last_at"]} for row in rows}
