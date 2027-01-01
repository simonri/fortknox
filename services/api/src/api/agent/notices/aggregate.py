"""A company's active notices for one user (port of src/lib/notices/aggregate.ts)."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.agent import repository
from api.agent.notices import categories
from api.agent.notices.types import NOTICE_PRIORITY, Notice, NoticeCategory
from api.common.logger import create_logger

log = create_logger("notices")

type DeferReap = Callable[[Callable[[], Awaitable[None]]], None]


async def get_company_notices(
  session: AsyncSession, company_id: UUID, *, user_id: UUID, now: datetime | None = None, defer_reap: DeferReap | None = None
) -> list[Notice]:
  """getCompanyNotices: every active notice the user has not dismissed, in NOTICE_PRIORITY order. Each detector soft-fails to
  None, and a failed dismissal read shows everything: over-showing a real problem beats hiding it.

  The caller's dismissals of a category that is healthy describe a state that is gone, and are deleted here (the contract is on
  Notice). `defer_reap` takes that delete instead of it running before the answer."""
  at = now or datetime.now(UTC)
  found = [
    await categories.detect_no_fiscal_year(session, company_id),
    await categories.detect_broken_bank_connections(session, company_id),
    *await categories.detect_bank_switch_notices(session, company_id, at),
    await categories.detect_skv_disconnected(session, user_id, company_id, at),
    await categories.detect_pos_connection_action(session, company_id),
    await categories.detect_backup_failing(session, company_id),
    await categories.detect_expiring_bank_connections(session, company_id, at),
    await categories.detect_skv_unexplained(session, company_id),
    await categories.detect_other_account_hint(session, company_id, user_id),
  ]
  by_category: dict[NoticeCategory, Notice] = {notice["category"]: notice for notice in found if notice is not None}
  dismissed = await _dismissed_ids(session, company_id, user_id)

  healthy = tuple(f"{category}:" for category in NOTICE_PRIORITY if category not in by_category)
  stale = [notice_id for notice_id in dismissed if notice_id.startswith(healthy)]
  if stale:

    async def reap() -> None:
      await _reap_stale_dismissals(session, company_id, user_id, stale)

    if defer_reap is not None:
      defer_reap(reap)
    else:
      await reap()

  return [by_category[category] for category in NOTICE_PRIORITY if category in by_category and by_category[category]["id"] not in dismissed]


async def _reap_stale_dismissals(session: AsyncSession, company_id: UUID, user_id: UUID, stale: Sequence[str]) -> None:
  """Best effort: a row left behind is tried again on the next read."""
  try:
    async with session.begin_nested():
      await repository.delete_notice_dismissals(session, company_id, user_id, stale)
  except Exception as err:
    log.warn("stale notice dismissal reap failed", {"companyId": str(company_id), "reason": db_message(err)})


async def _dismissed_ids(session: AsyncSession, company_id: UUID, user_id: UUID) -> set[str]:
  try:
    async with session.begin_nested():
      return await repository.dismissed_notice_ids(session, company_id, user_id)
  except Exception as err:
    log.error("notice dismissal read failed", {"companyId": str(company_id), "reason": db_message(err)})  # noqa: TRY400 (the ported logger)
    return set()
