"""src/lib/agent-skills/community-notify.ts. Stubs (PLAN 4.10), needed by agent.api.01 (PATCH /skills/{id} and the actor
agent.community_sync); agent.api.02 ports the file."""

from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


class PublishedNotifyResult(TypedDict):
  notified: list[str]
  # Published, but the page on the website is not up yet: asked again next hour.
  waiting: list[str]
  failed: list[str]


async def notify_published_authors(session: AsyncSession) -> PublishedNotifyResult:
  """notifyPublishedAuthors: tell each author whose item's page is now live, once."""
  raise PortStub("src/lib/agent-skills/community-notify.ts:notifyPublishedAuthors")


async def notify_reviewers_of_submission(session: AsyncSession, *, title: str, handle: str, kind: str, review_url: str) -> None:
  """notifyReviewersOfSubmission: mail the reviewers about a share. Never raises: the share is saved either way."""
  raise PortStub("src/lib/agent-skills/community-notify.ts:notifyReviewersOfSubmission")
