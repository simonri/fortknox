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


async def unattended_settlement_may_match(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
  """unattendedSettlementMayMatch: whether settling this supplier invoice without a person may book what a block holds
  (accounted#145). Only a settlement that books the purchase itself can: an invoice with no registration verifikat. `invoice` has
  its supplier and items. Stubbed for banking.delta.18's payment orders."""
  if invoice.get("registration_journal_entry_id"):
    return False
  if not await load_active_booking_review_rules(session, company_id):
    return False
  raise PortStub("src/lib/booking-review/check.ts:unattendedSettlementMayMatch")


def is_person_review(actor: CommitActor | None) -> bool:
  """isPersonReview: whether the commit actor is a person booking from the review: what a matched booking needs."""
  return actor is not None and actor.type == "user" and not actor.without_review
