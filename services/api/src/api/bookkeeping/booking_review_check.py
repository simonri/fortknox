"""The doors' question (accounted#130 step 2; src/lib/booking-review/check.ts): would this booking of a bank row match one
of the company's booking review rules?

Stubs (PLAN 4.10) for banking.delta.16's bulk-book door; bookkeeping.api.13 ports the file with the matching of
match.ts. A company without rules matches nothing; one with rules stops at the PortStub, so no door books past a rule.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import CommitActor
from api.bookkeeping.booking_review_rules import load_active_booking_review_rules
from api.common.port_stub import PortStub


async def match_booking_of_rows(
  session: AsyncSession,
  company_id: UUID | str,
  rows: Sequence[Mapping[str, Any]],
  lines: Sequence[Mapping[str, Any]],
  rules: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
  """matchBookingOfRows: the rules a booking of these rows with these lines matches."""
  if not (rules if rules is not None else await load_active_booking_review_rules(session, company_id)):
    return []
  raise PortStub("src/lib/booking-review/check.ts:matchBookingOfRows")


def is_person_review(actor: CommitActor | None) -> bool:
  """isPersonReview: whether the commit actor is a person booking from the review (the TS's withoutReview flag comes with
  bookkeeping's actor context)."""
  return actor is not None and actor.type == "user"
