"""What the public website may show of the community (ports of src/lib/agent-skills/community-approved.ts and
community-approval.ts): the items every company's AI gets, each with the fingerprint of the exact text a reviewer approved.
The website lists a folder of erp-mafia/accounted-skills only when its SKILL.md hashes to that fingerprint, so a merge nobody
approved, or an edit made on GitHub after the approval, is never shown as reviewed."""

import hashlib
from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.reconciliation import db


class ApprovedCommunityItem(TypedDict):
  slug: str
  # SHA-256 of the trimmed SKILL.md text (community_body_sha).
  sha: str


def community_body_sha(text: str) -> str:
  """The fingerprint an approval pins: SHA-256 of the SKILL.md text, trimmed the way the sync stores it. Any other text,
  however small the change, waits for a new approval."""
  return hashlib.sha256(js_trim(text).encode()).hexdigest()


async def load_approved_community_items(session: AsyncSession) -> list[ApprovedCommunityItem]:
  rows = await db.rows(
    session,
    """
    SELECT id, body, trigger_signals->>'approved_sha' AS approved_sha FROM agent_atom_registry
     WHERE tier = 'community' AND is_active AND mcp_exposed AND parent_atom_id IS NULL AND body <> '' ORDER BY id
    """,
  )
  # Exposed means approved, and the approval pins one text. A row whose stored text is not the approved one is left out rather
  # than vouched for.
  hashed = [(row, community_body_sha(row["body"])) for row in rows]
  return [{"slug": row["id"].removeprefix("community/"), "sha": sha} for row, sha in hashed if row["approved_sha"] == sha]
