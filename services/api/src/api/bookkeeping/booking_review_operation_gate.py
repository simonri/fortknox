"""Hard blocks at the approval doors (accounted#130 step 2, #145, #166; port of src/lib/booking-review/operation-gate.ts).

A staged booking of a bank row (categorize_transaction), an utlägg (create_expense_claim) or a supplier invoice from the
Inkorg that a booking review rule matches is approved only by a person in the app, one at a time: never through v1, MCP, a
grant or a bulk approval. When the company has set booking_review limits (company_attest_limits), the person also needs one
that covers the amount. Both refusals come before the operation is claimed (and, for an invoice, before an ankomstnummer
is drawn), so it stays pending for the person who may approve it. commit_journal_entry holds the same line whatever the
doors do, and an operation it refuses goes back to pending too. The supplier invoice's judge lives with the doors that ask
(lib/pending-operations/staged-booking-review.ts, agent's).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_review import (
  BookingReviewBankRow,
  BookingReviewFacts,
  MatchedBookingReviewRule,
  bank_row_facts,
  facts_from_lines,
  grant_counterparty_key,
  match_booking_review_rules,
  vat_classes_of_treatment,
)
from api.bookkeeping.booking_review_rpc import BookingReviewLimitCover, booking_review_limit_cover
from api.bookkeeping.booking_review_rules import load_active_booking_review_rules

# The operation types a hard block judges before their executor runs.
BOOKING_REVIEW_OPERATION_TYPES = frozenset(("categorize_transaction", "create_expense_claim"))


@dataclass(frozen=True, slots=True)
class OperationBookingReview:
  """`matched`: the rules that match; empty when what it books could not be judged and the company has rules.
  `amount_sek`: the bank row's (or the invoice's) amount in SEK, what a booking_review limit is judged on."""

  matched: list[MatchedBookingReviewRule]
  amount_sek: Decimal


def _preview_lines(preview: Any) -> list[Mapping[str, Any]] | None:
  lines = preview.get("lines") if isinstance(preview, Mapping) else None
  if not isinstance(lines, list) or not lines:
    return None
  if any(not isinstance(line, Mapping) or not isinstance(line.get("account_number"), str) for line in lines):
    return None
  return lines


async def _read(session: AsyncSession, sql: str, company_id: UUID | str, row_id: Any) -> Mapping[str, Any] | None:
  """The company's row, or None: a row the database cannot read is one that is not there, as the TS ignored the read's
  error (commit_journal_entry still holds the line)."""
  try:
    async with session.begin_nested():
      rows = await session.execute(text(f"{sql} WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"), {"id": str(row_id), "c": str(company_id)})
      return rows.mappings().one_or_none()
  except DBAPIError:
    return None


async def _facts(session: AsyncSession, company_id: UUID | str, op: Mapping[str, Any]) -> tuple[BookingReviewFacts, Decimal] | None:
  """What the staged operation books and its amount; None when it names no booking to judge."""
  preview = op.get("preview_data") or {}
  if op["operation_type"] == "create_expense_claim":
    lines = _preview_lines(preview.get("verifikat"))
    if lines is None:
      return None
    seller = None
    if preview.get("inbox_item_id"):
      item = await _read(session, "SELECT extracted_data->'supplier'->>'name' AS seller FROM invoice_inbox_items", company_id, preview["inbox_item_id"])
      seller = item["seller"] if item is not None else None
    amount_sek = Decimal(str(preview.get("amount_sek") or 0))
    return facts_from_lines(lines, [BookingReviewBankRow(grant_counterparty_key(seller, None, None), amount_sek)]), amount_sek

  params = op.get("params") or {}
  transaction_id = params.get("transaction_id")
  if not isinstance(transaction_id, str):
    return None
  tx = await _read(session, "SELECT merchant_name, original_description, description, amount, amount_sek FROM transactions", company_id, transaction_id)
  if tx is None:
    return None
  row = bank_row_facts(tx)
  amount_sek = row.amount_sek or Decimal(0)
  lines = _preview_lines(preview)
  if lines is not None:
    return facts_from_lines(lines, [row]), amount_sek
  accounts = [a for a in (preview.get("debit_account"), preview.get("credit_account")) if isinstance(a, str)]
  return BookingReviewFacts(accounts, [row], vat_classes_of_treatment(params.get("vat_treatment"))), amount_sek


async def operation_booking_review(session: AsyncSession, company_id: UUID | str, op: Mapping[str, Any]) -> OperationBookingReview | None:
  """operationBookingReview: the rules the staged booking (`operation_type`, `params`, `preview_data`) matches, or None
  when none does (or the operation books no bank row). Judged on the lines its preview shows the approver; a preview
  without lines is judged on its two accounts and the staged VAT treatment."""
  if op["operation_type"] not in BOOKING_REVIEW_OPERATION_TYPES:
    return None
  rules = await load_active_booking_review_rules(session, company_id)
  if not rules:
    return None
  judged = await _facts(session, company_id, op)
  if judged is None:
    return None
  facts, amount_sek = judged
  matched = match_booking_review_rules(rules, facts)
  return OperationBookingReview(matched, amount_sek) if matched else None


async def booking_review_limit_covers(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, amount_sek: Decimal) -> BookingReviewLimitCover:
  """bookingReviewLimitCovers: whether the person's booking_review limit covers the amount. An unreadable table refuses
  nothing here: commit_reviewed_journal_entry checks the same limit in the transaction that posts."""
  try:
    async with session.begin_nested():
      return await booking_review_limit_cover(session, company_id, user_id, amount_sek)
  except DBAPIError:
    return BookingReviewLimitCover(covered=True, limit_sek=None, has_limit=False)
