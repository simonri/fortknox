"""Reads and writes of vat_check_reviews (src/lib/vat/check-review-store.ts): the append-only record of who accepted which
momsdeklaration WARNING for which period. The rules (what is reviewable, the fingerprint) are check_reviews.py; marking and
withdrawing are check_review_service.py."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.zod import js_trim
from api.vat.check_reviews import VatCheckReview, VatCheckReviewSource
from api.vat.repository import VatCheckReviewRepository


class VatCheckReviewPeriod(TypedDict):
  """A VAT period as the reviews key it: its own dates (a helårsmoms period is its räkenskapsår)."""

  type: str
  start: str
  end: str


async def _reviewer_labels(repository: VatCheckReviewRepository, user_ids: Sequence[str]) -> dict[str, str]:
  """Names for the people behind reviews; empty when they cannot be read."""
  if not user_ids:
    return {}
  try:
    async with repository.session.begin_nested():
      profiles = await repository.list_profiles(sorted(set(user_ids)))
  except Exception:  # a review without a name still stands
    return {}
  labels = {str(p["id"]): js_trim(p["full_name"] or "") or js_trim(p["email"] or "") for p in profiles}
  return {user_id: label for user_id, label in labels.items() if label}


async def list_vat_check_reviews(
  session: AsyncSession, company_id: UUID | str, period: Mapping[str, Any], *, with_labels: bool = False
) -> list[VatCheckReview]:
  """listVatCheckReviews: the reviews in force for a period (`start`, `end`): per check code the latest row, kept only when
  it is a review (a later withdrawal ends it). Whether a review still matches the current figures is
  apply_vat_check_reviews' call. `with_labels` (the TS's labelClient) names the reviewers."""
  repository = VatCheckReviewRepository(session, company_id)
  latest: dict[str, dict[str, Any]] = {}
  for row in await repository.list_for_period(period["start"], period["end"]):
    latest.setdefault(row["check_code"], pg_row(row))
  reviewed = [row for row in latest.values() if row["action"] == "reviewed" and row["fingerprint"]]
  labels = await _reviewer_labels(repository, [row["actor"] for row in reviewed]) if with_labels else {}
  return [
    {
      "check_code": row["check_code"],
      "fingerprint": row["fingerprint"],
      "reviewed_at": row["created_at"],
      "reviewed_by": row["actor"],
      "reviewed_by_label": labels.get(row["actor"]),
      "note": row["note"],
      "source": row["source"],
    }
    for row in reviewed
  ]


async def insert_vat_check_review_row(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  period: VatCheckReviewPeriod,
  check_code: str,
  action: Literal["reviewed", "withdrawn"],
  fingerprint: str | None,
  note: str | None,
  source: VatCheckReviewSource,
  actor: UUID | str,
) -> str:
  """insertVatCheckReviewRow: append one row; answers its created_at. The INSERT policy held a browser session to its active
  company, a writing role and its own name; an approved agent proposal was written as the service role, past it."""
  repository = VatCheckReviewRepository(session, company_id)
  if source == "web" and not await repository.caller_may_insert(actor):
    raise PermissionError('new row violates row-level security policy for table "vat_check_reviews"')
  row = await repository.insert(
    period_type=period["type"],
    period_start=period["start"],
    period_end=period["end"],
    check_code=check_code,
    action=action,
    fingerprint=fingerprint if action == "reviewed" else None,
    note=note,
    source=source,
    actor=actor,
  )
  created_at: str = pg_row(row)["created_at"]
  return created_at
