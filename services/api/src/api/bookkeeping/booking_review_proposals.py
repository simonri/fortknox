"""Booking review rules on a bank row's suggestions (accounted#130 step 2; port of src/lib/booking-review/proposals.ts).
A suggestion has no lines yet, so it is judged on the accounts it names (both legs and a learned pattern's lines) and on
the VAT its treatment books; a suggestion with no treatment counts as meeting any VAT criterion, so it asks. The booking
itself is judged again on its lines by commit_journal_entry. Pure."""

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from api.bookkeeping.booking_review import (
  BookingReviewFacts,
  BookingReviewRule,
  BookingReviewVatClass,
  bank_row_facts,
  match_booking_review_rules,
  vat_classes_from_lines,
  vat_classes_of_treatment,
)


def _pattern_vat_classes(pattern: Sequence[Mapping[str, Any]] | None) -> list[BookingReviewVatClass] | None:
  """patternVatClasses: the VAT a learned pattern books, read off its lines as vat_classes_from_lines reads a verifikat's:
  its VAT lines' accounts and rates. None without a pattern (not known: any VAT criterion counts as met)."""
  if not pattern:
    return None
  classes: set[BookingReviewVatClass] = set()
  for line in pattern:
    if line["type"] != "vat":
      continue
    from_account = vat_classes_from_lines([{"account_number": line["account"]}])
    if from_account[0] != "none":
      classes.update(from_account)
      continue
    try:
      rate = Decimal(str(line.get("vat_rate")))
    except InvalidOperation:
      return None
    if not rate.is_finite() or rate <= 0:
      return None
    classes.add("standard_25" if rate >= Decimal("0.185") else "reduced_12" if rate >= Decimal("0.09") else "reduced_6")
  return sorted(classes) if classes else ["none"]


def proposal_facts(proposal: Mapping[str, Any], tx: Mapping[str, Any]) -> BookingReviewFacts:
  """proposalFacts: what a suggestion for the row would book, as a rule judges it."""
  booking = proposal["booking"]
  by_account = booking["kind"] == "account"
  pattern = proposal.get("line_pattern")
  accounts = [proposal.get("debit_account"), proposal.get("credit_account"), *(line["account"] for line in pattern or [])]
  if by_account:
    accounts.append(booking["account"])
  treatment = proposal.get("vat_treatment")
  if treatment is None and by_account:
    treatment = booking["vat_treatment"]
  vat_classes = vat_classes_of_treatment(treatment)
  return BookingReviewFacts(
    list(dict.fromkeys(a for a in accounts if a)), [bank_row_facts(tx)], vat_classes if vat_classes is not None else _pattern_vat_classes(pattern)
  )


def mark_blocked_proposals(proposals: list[dict[str, Any]], tx: Mapping[str, Any], rules: Sequence[BookingReviewRule]) -> list[dict[str, Any]]:
  """markBlockedProposals: the row's proposals, each one a rule matches marked review_blocked."""
  if not rules:
    return proposals
  return [{**p, "review_blocked": True} if match_booking_review_rules(rules, proposal_facts(p, tx)) else p for p in proposals]
