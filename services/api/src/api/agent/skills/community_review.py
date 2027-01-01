"""src/lib/agent-skills/community-review.ts: the review of shared own items before anything is public. Stubs (PLAN 4.10),
needed by agent.api.01 (the /community/** review routes); agent.api.02 ports the file.

Accounted ran these with its service role: submissions belong to every company, so the caller has checked the reviewer, and
the owner's writes must not go through the reviewer's own row permissions."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_submissions_for_review(session: AsyncSession) -> list[dict[str, Any]]:
  """loadSubmissionsForReview: every submitted item with the exact SKILL.md that would be published and its privacy screen."""
  raise PortStub("src/lib/agent-skills/community-review.ts:loadSubmissionsForReview")


async def load_pending_items(session: AsyncSession) -> list[dict[str, Any]]:
  """loadPendingItems: merged texts no reviewer has approved."""
  raise PortStub("src/lib/agent-skills/community-review.ts:loadPendingItems")


async def load_withdrawn_items(session: AsyncSession) -> list[dict[str, Any]]:
  """loadWithdrawnItems: texts their authors withdrew that are still in the repository."""
  raise PortStub("src/lib/agent-skills/community-review.ts:loadWithdrawnItems")


async def send_back_submission(session: AsyncSession, submission_id: str, reason: str) -> bool:
  """sendBackSubmission: private again, with why; False when it is not submitted."""
  raise PortStub("src/lib/agent-skills/community-review.ts:sendBackSubmission")


async def approve_submission(session: AsyncSession, submission_id: str) -> bool:
  """approveSubmission: record the approval of the submission's exact SKILL.md; False when it is not waiting."""
  raise PortStub("src/lib/agent-skills/community-review.ts:approveSubmission")


async def approve_pending_item(session: AsyncSession, slug: str, sha: str) -> bool:
  """approvePendingItem: expose a merged text to every company's AI, only while it is the text the reviewer read."""
  raise PortStub("src/lib/agent-skills/community-review.ts:approvePendingItem")
