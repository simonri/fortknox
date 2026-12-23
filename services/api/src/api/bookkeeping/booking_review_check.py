"""The doors' question (accounted#130 step 2; port of src/lib/booking-review/check.ts): would this booking of a bank row
match one of the company's booking review rules? Every door that books a bank row without a person's review asks here
first and refuses, skips or stages a match; commit_journal_entry asks the same last."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import CommitActor
from api.bookkeeping.booking_review import (
  BookingReviewBankRow,
  BookingReviewFacts,
  BookingReviewRule,
  MatchedBookingReviewRule,
  bank_row_facts,
  facts_from_lines,
  grant_counterparty_key,
  match_booking_review_rules,
)
from api.bookkeeping.booking_review_rules import load_active_booking_review_rules
from api.currency.currency_utils import sek_of_foreign


async def match_booking_of_rows(
  session: AsyncSession,
  company_id: UUID | str,
  rows: Sequence[Mapping[str, Any]],
  lines: Sequence[Mapping[str, Any]],
  rules: Sequence[BookingReviewRule] | None = None,
) -> list[MatchedBookingReviewRule]:
  """matchBookingOfRows: the rules a booking of these rows with these lines matches. Pass `rules` when a batch read them
  once."""
  active = rules if rules is not None else await load_active_booking_review_rules(session, company_id)
  if not active:
    return []
  return match_booking_review_rules(active, facts_from_lines(lines, [bank_row_facts(row) for row in rows]))


def is_person_review(actor: CommitActor | None) -> bool:
  """isPersonReview: whether the commit actor is a person booking from the review: what a matched booking needs."""
  return actor is not None and actor.type == "user" and not actor.without_review


async def unattended_settlement_may_match(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
  """unattendedSettlementMayMatch: whether settling this supplier invoice (with its `supplier` and `items`) without a
  person may book what a block holds (accounted#145). Only a settlement that books the purchase itself can: an invoice
  with no registration verifikat (kontantmetoden, or deferred booking registered first). Judged on the supplier and the
  bank row, the invoice amount and the items' accounts, with its VAT unknown, so any VAT criterion counts as met. A door
  that runs without a person (a bank payment order's own debit) leaves such a settlement to a person instead of drafting a
  verifikat commit_journal_entry refuses on every run."""
  if invoice.get("registration_journal_entry_id"):
    return False
  rules = await load_active_booking_review_rules(session, company_id)
  if not rules:
    return False
  total_sek = invoice.get("total_sek")
  amount_sek = total_sek if total_sek is not None else sek_of_foreign(invoice["total"], invoice.get("exchange_rate") or 1)
  accounts = [item.get(key) for item in invoice.get("items") or [] for key in ("account_number", "accrual_balance_account")]
  supplier = BookingReviewBankRow(grant_counterparty_key((invoice.get("supplier") or {}).get("name"), None, None), abs(Decimal(str(amount_sek))))
  facts = BookingReviewFacts(list(dict.fromkeys(a for a in accounts if a)), [bank_row_facts(row), supplier], None)
  return bool(match_booking_review_rules(rules, facts))
