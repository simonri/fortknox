"""Which row suggestions book from the row's Bokför without a review (port of src/lib/transactions/direct-booking.ts).

The ones the company has already decided: a mapping rule of its own that matched the row is the company's
instruction; a counterpart rule on 'auto', or a confirmed one booked the same way this many times, is a settled habit;
the assistant's read counts only when it is sure and a receipt was behind it. Everything else opens Granska bokföring
(books_without_review says why, case by case). Every direct booking carries Ångra on its toast.

Before the evidence, the company and the rule have their say (accounted#130): the company can switch one click off, a
person can set a rule to always review, and a rule learned from an imported history asks until a booking on it has
been reviewed here. A booking review rule (api.bookkeeping.booking_review) is the hardest say of all: no path books
what it matches without a person's review. review_reason is the one decision.
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

COUNTERPART_SEEN_FOR_DIRECT = 3
ASSISTANT_SURE = 0.8
"""Sure enough, with a receipt behind it, to book from the row without a review."""
ASSISTANT_LIKELY = 0.5
"""Worth putting ahead of a catalog keyword match on the row chip."""

DIRECT_BOOKING_POLICY_REVISION = 6
"""Bump by hand when review_reason decides differently for the same proposal and settings (test_direct_booking.py pins
this file's content to the revision)."""

DIRECT_BOOKING_POLICY_VERSION = (
  f"direct-booking.{DIRECT_BOOKING_POLICY_REVISION};assistant_sure={ASSISTANT_SURE};counterpart_seen={COUNTERPART_SEEN_FOR_DIRECT};calibrator=none"
)
"""The approval policy a decision's confidence band is evaluated under, recorded as suggestion_log.policy_version."""

type ConfidenceBand = Literal["direct", "review"]
"""direct: the row's Bokför books it without a review. review: it opens Granska bokföring."""

type ReviewReason = Literal["booking_blocked", "company_off", "rule_always_review", "rule_import_unconfirmed", "evidence"]
"""Why a proposal opens a review: a booking review rule matches it, the company switched one click off, a person set the
rule to always ask, no booking on an imported rule has been reviewed here, or the evidence is not settled enough."""


class DirectBookingSettings(TypedDict):
  """The company's say: company_settings.direct_booking_enabled. Off: every suggestion opens a review, whatever its
  evidence."""

  enabled: bool


DIRECT_BOOKING_ON: DirectBookingSettings = {"enabled": True}
"""What the column defaults to, and what a company that never touched it has."""


def rule_review_flags(template: Mapping[str, Any]) -> dict[str, bool]:
  """ruleReviewFlags: the say of a learned counterpart rule about booking on it without a review. An imported rule is
  unconfirmed while its source is still 'sie_import': the first reviewed booking on it is learned as 'user_approved',
  and that lifts it."""
  return {"rule_always_review": template.get("always_review") is True, "rule_import_unconfirmed": template.get("source") == "sie_import"}


def asked_for_review(rule: Mapping[str, Any], settings: Mapping[str, Any]) -> ReviewReason | None:
  """The company's and the rule's say, before any evidence is read."""
  if rule.get("review_blocked"):
    return "booking_blocked"
  if not settings["enabled"]:
    return "company_off"
  if rule.get("rule_always_review"):
    return "rule_always_review"
  if rule.get("rule_import_unconfirmed"):
    return "rule_import_unconfirmed"
  return None


def review_reason(s: Mapping[str, Any], settings: Mapping[str, Any]) -> ReviewReason | None:
  """Why this proposal opens a review under these settings, or None: the one decision."""
  return asked_for_review(s, settings) or (None if books_without_review(s) else "evidence")


def review_required(s: Mapping[str, Any], settings: Mapping[str, Any]) -> bool:
  return review_reason(s, settings) is not None


def books_without_review(s: Mapping[str, Any]) -> bool:
  """The evidence half: whether what is known about a SuggestedTemplate is settled enough to skip a review."""
  # A match the assistant's read took down from the row is the opposite of a settled decision.
  if s.get("contested"):
    return False
  # Money against the counterpart's learned direction (a likely refund, crm#1598): the habit was learned the other way.
  if s.get("direction_mismatch"):
    return False
  # The read puts the purchase in another reverse-charge box: the invoice decides that (accounted#37).
  if s.get("read_reverse_charge_kind"):
    return False
  # A learned pair's box that nothing confirms: it books the EU-service default, and the seller may be outside the EU.
  if s.get("reverse_charge_box_unconfirmed"):
    return False
  # A read where an auto-learned mapping row no longer read would have proposed takes its place, never its one click.
  if s.get("replaces_learned_rule"):
    return False
  # Moms of no one rate: the underlag's moms is stated in the review, whatever the habit or the rule says.
  if s.get("vat_unknown"):
    return False
  source = s.get("source")
  # How the counterparty was booked before is no rule, whatever its count.
  if source == "precedent":
    return False
  # A matched mapping rule of the company's own that does not ask for a review. System defaults (company_id null)
  # are the catalog in disguise.
  if source == "rule":
    return bool(s.get("rule_own")) and not s.get("rule_requires_review")
  if source == "counterparty":
    # The rules ladder: 'auto' books on its own; a confirmed rule ('propose') is a habit once it has been booked this
    # way enough times; a rule the system only proposed ('proposed') never books without a person.
    mode = s.get("rule_mode")
    if mode == "auto":
      return True
    if mode in ("proposed", "paused"):
      return False
    seen = s.get("seen_count")
    return (seen if seen is not None else 0) >= COUNTERPART_SEEN_FOR_DIRECT
  if source == "assistant":
    return bool(s.get("has_underlag")) and s["confidence"] >= ASSISTANT_SURE
  return False


def confidence_band(s: Mapping[str, Any], settings: Mapping[str, Any]) -> ConfidenceBand:
  """The band a proposal falls in under DIRECT_BOOKING_POLICY_VERSION and the company's settings."""
  return "review" if review_required(s, settings) else "direct"
