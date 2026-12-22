"""Which row suggestions book from the row's Bokför without a review (port of src/lib/transactions/direct-booking.ts).

The ones the company has already decided: a mapping rule of its own that matched the row is the company's
instruction; a counterpart rule on 'auto', or a confirmed one booked the same way this many times, is a settled habit;
the assistant's read counts only when it is sure and a receipt was behind it. A template merely used lately
('recent'), a catalog keyword match, and a rule the system only proposed all open Granska bokföring. Every direct
booking carries Ångra on its toast.
"""

from collections.abc import Mapping
from typing import Any, TypedDict

COUNTERPART_SEEN_FOR_DIRECT = 3
ASSISTANT_SURE = 0.8
"""Sure enough, with a receipt behind it, to book from the row without a review."""
ASSISTANT_LIKELY = 0.5
"""Worth putting ahead of a catalog keyword match on the row chip."""


def books_without_review(s: Mapping[str, Any]) -> bool:
  """booksWithoutReview over a SuggestedTemplate's source, seen_count, confidence, has_underlag, rule_mode, rule_own
  and rule_requires_review."""
  source = s.get("source")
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


# Head of direct-booking.ts not ported yet (platform.api.09 needs them for api.common.composition.bank_line_suggestions)

DIRECT_BOOKING_POLICY_REVISION = 6
DIRECT_BOOKING_POLICY_VERSION = (
  f"direct-booking.{DIRECT_BOOKING_POLICY_REVISION};assistant_sure={ASSISTANT_SURE};counterpart_seen={COUNTERPART_SEEN_FOR_DIRECT};calibrator=none"
)
"""direct-booking.ts DIRECT_BOOKING_POLICY_VERSION at f55bc8614. Value stub (RULINGS 1)."""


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


def confidence_band(proposal: Mapping[str, Any], direct_booking: Mapping[str, Any]) -> str:
  """direct-booking.ts confidenceBand at f55bc8614. Stub (PLAN 4.10)."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/transactions/direct-booking.ts:confidenceBand")
