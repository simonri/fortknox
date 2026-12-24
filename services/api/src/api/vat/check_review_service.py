"""Marking a momsdeklaration WARNING reviewed for a period, and taking the review back (src/lib/vat/check-review-service.ts,
crm#1171). One set of rules for both doors: the dashboard route /reports/vat-declaration/check-reviews (source 'web') and the
staged MCP tool gnubok_mark_vat_check_reviewed (source 'agent', written when a person approves it).

The finding and its fingerprint are recomputed here from the books, never taken from the caller: the server decides what is
being reviewed. A caller that saw the finding may pass the fingerprint it saw; when the figures moved in between the review
is refused instead of accepting figures nobody looked at.

Results are the TS's: `{"ok": True, ...}` or `{"ok": False, "code": ...}` with VAT_CHECK_NOT_FOUND, VAT_CHECK_NOT_REVIEWABLE,
VAT_CHECK_CHANGED or VAT_CHECK_REVIEW_NOT_FOUND.
"""

from dataclasses import dataclass
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.reports import service as reports
from api.reports import vat_close_check, vat_declaration
from api.vat.check_review_store import VatCheckReviewPeriod, insert_vat_check_review_row, list_vat_check_reviews
from api.vat.check_reviews import VatCheckReviewInputs, VatCheckReviewMark, VatCheckReviewSource, is_reviewable_vat_check, vat_check_fingerprint
from api.vat.kontantmetod_cutoff_vat_facts import fetch_kontantmetod_cutoff_vat_facts

type VatCheckReviewErrorCode = Literal["VAT_CHECK_NOT_FOUND", "VAT_CHECK_NOT_REVIEWABLE", "VAT_CHECK_CHANGED", "VAT_CHECK_REVIEW_NOT_FOUND"]


@dataclass(frozen=True, slots=True, kw_only=True)
class VatCheckReviewTarget:
  period_type: str
  year: int  # Calendar year; for yearly, the year the räkenskapsår ends (or pass fiscal_period_id).
  period: int
  check_code: str
  fiscal_period_id: UUID | str | None = None  # Yearly only: the räkenskapsår the web view names the period by.


class VatCheckReviewPreview(TypedDict):
  period: VatCheckReviewPeriod
  check_code: str
  message: str
  fingerprint: str
  current_review: VatCheckReviewMark | None  # The period's review of this finding while its figures are unchanged.


def _refused(code: VatCheckReviewErrorCode) -> dict[str, Any]:
  return {"ok": False, "code": code}


async def preview_vat_check_review(session: AsyncSession, company_id: UUID | str, target: VatCheckReviewTarget) -> dict[str, Any]:
  """previewVatCheckReview: the finding as the books show it now, `{ok, preview}`, or why it cannot be reviewed."""
  declaration = await vat_declaration.calculate_vat_declaration(
    session, company_id, target.period_type, target.year, target.period, fiscal_period_id=target.fiscal_period_id
  )
  declared = declaration["period"]
  # The same findings the reporters show, the kontantmetoden cut-off WARNINGs included (#3440), so a person can review the
  # one they saw.
  verdict = await vat_close_check.vat_filing_verdict(
    session,
    company_id,
    declaration,
    fiscal_period_id=target.fiscal_period_id,
    kontantmetod_cutoff=await fetch_kontantmetod_cutoff_vat_facts(session, company_id, declared["start"], declared["end"]),
  )
  inputs: VatCheckReviewInputs = {"declaration": declaration, "gaps": verdict["gaps"]}
  findings = [check for check in verdict["checks"] if check["code"] == target.check_code]
  if not findings:
    return _refused("VAT_CHECK_NOT_FOUND")
  # One finding per code is the norm (the gap fold adds RC_BASIS_MISSING only when the aggregate did not); with two, an ERROR
  # among them decides.
  check = next((finding for finding in findings if finding["status"] == "ERROR"), findings[0])
  if not is_reviewable_vat_check(check, inputs):
    return _refused("VAT_CHECK_NOT_REVIEWABLE")
  fingerprint = vat_check_fingerprint(check, inputs)
  period: VatCheckReviewPeriod = {"type": declared["type"], "start": declared["start"], "end": declared["end"]}
  reviews = await list_vat_check_reviews(session, company_id, period)
  stored = next((r for r in reviews if r["check_code"] == target.check_code and r["fingerprint"] == fingerprint), None)
  current: VatCheckReviewMark | None = stored and {
    "reviewed_at": stored["reviewed_at"],
    "reviewed_by": stored["reviewed_by"],
    "reviewed_by_label": None,
    "note": stored["note"],
    "source": stored["source"],
  }
  preview: VatCheckReviewPreview = {
    "period": period,
    "check_code": target.check_code,
    "message": check["message"],
    "fingerprint": fingerprint,
    "current_review": current,
  }
  return {"ok": True, "preview": preview}


async def mark_vat_check_reviewed(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  target: VatCheckReviewTarget,
  *,
  source: VatCheckReviewSource,
  note: str | None = None,
  expected_fingerprint: str | None = None,
  dry_run: bool = False,
) -> dict[str, Any]:
  """markVatCheckReviewed: `{ok, data}` (the mark with `period`, `check_code`, `fingerprint` and `changed`, False when the
  same review with the same note was already in force and nothing was written), or `{ok, dry_run, preview}` on a dry run.
  `expected_fingerprint` is the one the caller saw; refused as VAT_CHECK_CHANGED when the books moved since."""
  outcome = await preview_vat_check_review(session, company_id, target)
  if not outcome["ok"]:
    return outcome
  preview: VatCheckReviewPreview = outcome["preview"]
  if expected_fingerprint and expected_fingerprint != preview["fingerprint"]:
    return _refused("VAT_CHECK_CHANGED")
  if dry_run:
    return {"ok": True, "dry_run": True, "preview": preview}

  note = js_trim(note or "") or None
  reviewed = {"period": preview["period"], "check_code": preview["check_code"], "fingerprint": preview["fingerprint"]}
  current = preview["current_review"]
  if current and current["note"] == note:
    return {"ok": True, "data": {**current, **reviewed, "changed": False}}
  reviewed_at = await insert_vat_check_review_row(
    session,
    company_id=company_id,
    period=preview["period"],
    check_code=preview["check_code"],
    action="reviewed",
    fingerprint=preview["fingerprint"],
    note=note,
    source=source,
    actor=user_id,
  )
  mark: VatCheckReviewMark = {"reviewed_at": reviewed_at, "reviewed_by": str(user_id), "reviewed_by_label": None, "note": note, "source": source}
  return {"ok": True, "data": {**reviewed, **mark, "changed": True}}


async def withdraw_vat_check_review(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, target: VatCheckReviewTarget, *, source: VatCheckReviewSource
) -> dict[str, Any]:
  """withdrawVatCheckReview: take a review back, so the warning nags again. Keyed by the period and code only (no
  recompute), so a review whose figures have since changed can be withdrawn too."""
  dates = await reports.resolve_period_dates(session, company_id, target.period_type, target.year, target.period, target.fiscal_period_id)
  period: VatCheckReviewPeriod = {"type": target.period_type, "start": dates["start"], "end": dates["end"]}
  if not any(review["check_code"] == target.check_code for review in await list_vat_check_reviews(session, company_id, period)):
    return _refused("VAT_CHECK_REVIEW_NOT_FOUND")
  await insert_vat_check_review_row(
    session, company_id=company_id, period=period, check_code=target.check_code, action="withdrawn", fingerprint=None, note=None, source=source, actor=user_id
  )
  return {"ok": True, "data": {"period": period, "check_code": target.check_code, "withdrawn": True}}
