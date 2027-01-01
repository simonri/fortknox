"""The mails of community sharing (port of src/lib/agent-skills/community-notify.ts): "Din instruktion är publicerad" to the
author once its page is live, and "Att granska" to the reviewers when an item is shared."""

from typing import Any, Final, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.skills.community_repo import community_page_url
from api.agent.skills.reviewers import community_reviewer_ids
from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.invariants.uuid import is_uuid
from api.companies.branding_config import get_branding
from api.mailer.community_templates import (
  PublishedEmailData,
  ReviewRequestEmailData,
  published_email_html,
  published_email_subject,
  published_email_text,
  review_request_email_html,
  review_request_email_subject,
  review_request_email_text,
)
from api.mailer.service import EmailService, SendEmailOptions, get_email_service
from api.reconciliation import db

log = structlog.get_logger("community.notify")

# How long the check that a published page answers on the website may take; a timeout fails that row only.
PAGE_CHECK_TIMEOUT_MS: Final = 10_000


class PublishedNotifyResult(TypedDict):
  notified: list[str]
  # Published, but the page on the website is not up yet: asked again next hour.
  waiting: list[str]
  failed: list[str]


async def _user_email(session: AsyncSession, user_id: str) -> str | None:
  if not is_uuid(user_id):
    return None
  row = await db.one(session, "SELECT email FROM users WHERE id = :id", {"id": UUID(user_id)})
  return row["email"] if row else None


async def _page_is_live(page_url: str) -> bool:
  page = await fetch_module.fetch(page_url, {"method": "HEAD", "signal": AbortSignal.timeout(PAGE_CHECK_TIMEOUT_MS)})
  await page.aclose()
  return page.is_success


async def _claim(session: AsyncSession, submission_id: str) -> bool:
  """Takes the row before its mail is sent, and commits: at most one mail per publication, whichever run gets there first, also
  when this one is cut off after sending."""
  claimed = await db.one(
    session,
    """
    UPDATE company_skills SET published_notified_at = now()
     WHERE id = CAST(:id AS uuid) AND share_status = 'published' AND published_notified_at IS NULL RETURNING id
    """,
    {"id": submission_id},
  )
  await session.commit()
  return claimed is not None


async def _release(session: AsyncSession, submission_id: str) -> None:
  """The next run tries again."""
  await db.execute(
    session,
    "UPDATE company_skills SET published_notified_at = NULL WHERE id = CAST(:id AS uuid) AND share_status = 'published'",
    {"id": submission_id},
  )
  await session.commit()


async def _send_published(session: AsyncSession, email: EmailService, row: dict[str, Any], page_url: str) -> bool | None:
  """Whether the author was told; None when there is no address to write to, and so nobody to retry for."""
  to = await _user_email(session, row["created_by"])
  if not to:
    return None
  mail = PublishedEmailData(title=row["name"], handle=row["author_handle"], page_url=page_url)
  sent = await email.send_email(
    SendEmailOptions(
      to=to,
      subject=published_email_subject(mail),
      html=published_email_html(mail),
      text=published_email_text(mail),
      reply_to=get_branding().support_email,
    )
  )
  return sent.success


async def notify_published_authors(session: AsyncSession) -> PublishedNotifyResult:
  """Tells each author whose item was published, once per publication, and only when its page answers: the website refreshes its
  approved list hourly, so a mail sent at approval would link to a page that is not there yet. The claim is released when the
  send fails or raises: one left standing would mean the author is never told. Runs after the hourly sync, in a session of its
  own: it commits each claim."""
  result: PublishedNotifyResult = {"notified": [], "waiting": [], "failed": []}
  email = get_email_service()
  if not email.is_configured():
    return result
  rows = await db.rows(
    session,
    """
    SELECT id, name, author_handle, created_by, published_atom_id FROM company_skills
     WHERE share_status = 'published' AND published_notified_at IS NULL AND published_atom_id IS NOT NULL
    """,
  )
  for row in rows:
    page_url = community_page_url(row["published_atom_id"].removeprefix("community/"))
    claimed = False
    try:
      if not await _page_is_live(page_url):
        result["waiting"].append(row["id"])
        continue
      claimed = await _claim(session, row["id"])
      if not claimed:
        continue
      sent = await _send_published(session, email, row, page_url)
      if sent:
        result["notified"].append(row["id"])
      if sent is not False:
        continue
    except Exception as error:
      # The claim is committed; what failed after it may have left the transaction unusable.
      await session.rollback()
      log.warning("Publish notification failed", submission=row["id"], error=str(error))
    result["failed"].append(row["id"])
    if claimed:
      try:
        await _release(session, row["id"])
      except Exception:
        # Nothing will ever mail this author now, so a person must.
        log.exception("Publish notification claim not released; the author is never told", submission=row["id"])
  return result


async def notify_reviewers_of_submission(session: AsyncSession, *, title: str, handle: str, kind: str, review_url: str) -> None:
  """Tells the reviewers that an item was shared and waits for them. Never raises: the share is already saved and listed on the
  review page."""
  try:
    email = get_email_service()
    ids = community_reviewer_ids()
    if not email.is_configured() or not ids:
      return
    to = [address for id_ in ids if (address := await _user_email(session, id_))]
    if not to:
      return
    mail = ReviewRequestEmailData(title=title, handle=handle, kind=kind, review_url=review_url)
    sent = await email.send_email(
      SendEmailOptions(to=to, subject=review_request_email_subject(mail), html=review_request_email_html(mail), text=review_request_email_text(mail))
    )
    if not sent.success:
      log.warning("Review request email failed", error=sent.error)
  except Exception as error:
    log.warning("Review request email failed", error=str(error))
