"""The reviewed commit of a booking a review rule matches (port of src/lib/bookkeeping/booking-review-commit.ts,
bookkeeping.api.14; ported early by bookkeeping.delta.20, whose commit_entry falls back to it, accounted#130 step 2).

commit_journal_entry refuses a draft a booking review rule matches with BOOKING_REVIEW_REQUIRED; only a person's
reviewed commit (a signed-in user, booking with the review in front of them, commit method user_accept) posts it,
through commit_reviewed_journal_entry. Any other commit raises BookingReviewRequiredError with nothing posted.
"""

import json
import math
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import booking_review_rpc, journal_rpc
from api.bookkeeping.actor_context import CommitActor
from api.bookkeeping.service import BookingReviewLimitError, BookingReviewRequiredError


def _message(error: Any) -> str | None:
  message = getattr(error, "message", None) if error is not None else None
  return message if isinstance(message, str) else None


def is_booking_review_refusal(error: Any) -> bool:
  """The RPC's refusal of a draft a review rule matches."""
  message = _message(error)
  return message is not None and message.startswith("BOOKING_REVIEW_REQUIRED")


def _js_number(value: Any) -> float:
  if isinstance(value, bool):
    return float(value)
  if isinstance(value, int | float):
    return float(value)
  try:
    return float(value) if isinstance(value, str) and value.strip() else (0.0 if isinstance(value, str) else math.nan)
  except ValueError:
    return math.nan


def booking_review_limit_error(error: Any) -> BookingReviewLimitError | None:
  """The reviewer's own booking_review limit refused the reviewed commit: the amount and the limit from its details."""
  message = _message(error)
  if message is None or not message.startswith("BOOKING_REVIEW_LIMIT"):
    return None
  amount: float | None = None
  limit: float | None = None
  details = getattr(error, "details", None)
  try:
    detail = json.loads(details) if details else None
    amount = _js_number(detail["amount_sek"]) if isinstance(detail, dict) and detail.get("amount_sek") is not None else None
    limit = _js_number(detail["limit_sek"]) if isinstance(detail, dict) and detail.get("limit_sek") is not None else None
  except (ValueError, TypeError):
    pass
  return BookingReviewLimitError(amount, limit)


def is_reviewed_commit(actor: CommitActor | None, commit_method: str | None) -> bool:
  """A person booking with the review in front of them."""
  return actor is not None and actor.type == "user" and not actor.without_review and commit_method == "user_accept"


async def commit_as_reviewed(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  entry_id: str,
  user_id: UUID | str,
  actor: CommitActor | None,
  commit_method: str | None,
  rubric_version: str | None,
) -> journal_rpc.RpcError | None:
  """Post the draft through commit_reviewed_journal_entry when this is a reviewed commit; the RPC's other refusals
  are returned (the caller reads them as commit_journal_entry's)."""
  if not is_reviewed_commit(actor, commit_method):
    raise BookingReviewRequiredError(entry_id)
  error: journal_rpc.RpcError | None = None
  try:
    await booking_review_rpc.commit_reviewed_journal_entry(session, company_id, entry_id, user_id, rubric_version, actor.label if actor else None)
  except journal_rpc.RpcError as e:
    error = e
  limit = booking_review_limit_error(error)
  if limit is not None:
    raise limit
  if is_booking_review_refusal(error):
    raise BookingReviewRequiredError(entry_id)
  return error
