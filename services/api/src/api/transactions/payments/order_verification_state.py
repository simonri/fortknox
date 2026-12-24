"""Where a company's verification (know your customer) at the payment provider stands, derived from the stored record
(company_payment_verifications) in one pure function (port of src/lib/payments/orders/verification-state.ts, ported early by
banking.api.14), so every surface tells the same story:

  not_started          nothing on file, no form ever created
  form_open            a form link exists, created less than 24 hours ago
  awaiting_signatory   that form was handed to a firmatecknare (mailed or copied for them) and is still live
  link_expired         the newest form link is older than 24 hours and the provider has not answered valid: a new link is needed
  valid                the provider answers valid, with the date it holds to
  expiring             valid, but that date is within 30 days
  expired              that date has passed, or the provider answers invalid after the company was once verified

A live form link outranks a lapsed verification (a renewal in progress is a renewal in progress), and a link created after the lapse
keeps the link states when it runs out; a link older than the lapse is history, and the state is expired. Dates are Swedish calendar
days (valid_until is a date the provider grants "through"); the 24 hours are an instant.

A record is a row as PostgREST carried it: {status, valid_until, link_created_at, link_expires_at, handed_off_at}, the instants ISO
text. The web keeps its own copy of the states in apps/web/src/lib/payments/orders/verification-state.ts.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypedDict

from api.common.dates import days_between_iso, end_of_day_iso_stockholm, today_iso_stockholm
from api.transactions.bank_feed_invites import iso_ms

type VerificationState = Literal["not_started", "form_open", "awaiting_signatory", "link_expired", "valid", "expiring", "expired"]
type ProviderVerificationStatus = Literal["valid", "invalid", "unknown"]

VERIFICATION_STATES: tuple[VerificationState, ...] = ("not_started", "form_open", "awaiting_signatory", "link_expired", "valid", "expiring", "expired")

VERIFICATION_LINK_TTL = timedelta(hours=24)
"""The hosted form link is accessible for 24 hours (the provider's documented limit)."""
VERIFICATION_RENEWAL_NOTICE_DAYS = 30
"""A verification inside its last 30 days is expiring: the nudge starts and the state says so."""

FORM_OUT_STATES: tuple[VerificationState, ...] = ("form_open", "awaiting_signatory")
"""States in which a form link is out and the provider may answer valid any moment: readers refresh."""
RENEWAL_DUE_STATES: tuple[VerificationState, ...] = ("expiring", "expired")
"""States the renewal nudge shows a worklist row for."""
NEEDS_LINK_STATES: tuple[VerificationState, ...] = ("not_started", "link_expired", "expiring", "expired")
"""States in which a new form link is the way forward (the button says Verifiera, Förnya or Skapa ny länk)."""


class DerivedVerification(TypedDict):
  state: VerificationState
  status: ProviderVerificationStatus
  valid_until: str | None
  link_expires_at: str | None
  """The current form link's expiry, while a link exists (live or not); None without one."""
  days_left: int | float | None
  """Whole days from today (Stockholm) to valid_until; negative once passed; None without a date."""
  renewal_form_open: bool
  """A live form link exists while the verification is still valid or expiring: a renewal in progress."""


def verification_link_expires_at(created_at: datetime) -> str:
  """The expiry of a form link created at `created_at`, as an ISO instant."""
  return iso_ms(created_at + VERIFICATION_LINK_TTL)


def _link_expiry(record: Mapping[str, Any]) -> str | None:
  if not record["link_created_at"]:
    return None
  return record["link_expires_at"] or verification_link_expires_at(datetime.fromisoformat(record["link_created_at"]))


def derive_verification_state(record: Mapping[str, Any] | None, now: datetime | None = None) -> DerivedVerification:
  now = now or datetime.now(UTC)
  if record is None:
    return {"state": "not_started", "status": "unknown", "valid_until": None, "link_expires_at": None, "days_left": None, "renewal_form_open": False}

  valid_until, link_expires_at = record["valid_until"], _link_expiry(record)
  days_left = days_between_iso(today_iso_stockholm(now), valid_until) if valid_until else None
  live = link_expires_at is not None and now < datetime.fromisoformat(link_expires_at)

  def derived(state: VerificationState, renewal_form_open: bool = False) -> DerivedVerification:
    return {
      "state": state,
      "status": record["status"],
      "valid_until": valid_until,
      "link_expires_at": link_expires_at,
      "days_left": days_left,
      "renewal_form_open": renewal_form_open,
    }

  if record["status"] == "valid":
    if days_left is not None and days_left < 0:
      return derived("expired")
    return derived("expiring" if days_left is not None and days_left <= VERIFICATION_RENEWAL_NOTICE_DAYS else "valid", live)

  # Not valid. A live form outranks everything else: it is the way out.
  if live:
    return derived("awaiting_signatory" if record["handed_off_at"] else "form_open")
  if valid_until is not None:
    # A link made after the lapse is this renewal's; one made before it is history.
    lapsed_at = datetime.fromisoformat(end_of_day_iso_stockholm(valid_until))
    after_lapse = bool(record["link_created_at"]) and datetime.fromisoformat(record["link_created_at"]) > lapsed_at
    return derived("link_expired" if after_lapse else "expired")
  return derived("link_expired" if record["link_created_at"] else "not_started")
