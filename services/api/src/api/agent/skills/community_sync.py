"""src/lib/agent-skills/community-sync.ts. Stub (PLAN 4.10), needed by agent.api.01 (the actor agent.community_sync);
agent.api.02 ports the file."""

from typing import Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


class CommunitySyncResult(TypedDict):
  published: list[str]
  updated: list[str]
  deactivated: list[str]
  # Submissions from the app that are now published.
  linked: list[str]
  # Merged texts no reviewer approved yet: stored, not exposed, listed for review.
  pending: list[str]
  # Withdrawn by their author but still in the repository: kept hidden, listed for removal.
  withdrawn: list[str]
  # Folders that could not be read, as {slug, error}: they are skipped, not half-published.
  skipped: list[dict[str, Any]]


async def sync_community_from_repo(session: AsyncSession) -> CommunitySyncResult:
  """syncCommunityFromRepo: what was merged into erp-mafia/accounted-skills community/ is published in the app."""
  raise PortStub("src/lib/agent-skills/community-sync.ts:syncCommunityFromRepo")
