"""Whether a company is ready to pay through the bank, and if not, what stands in the way (port of src/lib/payments/orders/readiness.ts,
ported early by banking.api.14): one answer for every surface that decides it, so none of them keeps its own copy of the rules.

  unavailable            bank payments are not open to the company: no provider on the installation, outside the pilot, no paid plan, or a
                         sandbox (the availability's reason says which; order_switched_on)
  no_account             open, but no account a payment can leave from
  ready                  a payment can be signed: the company is verified, or no account it can pay from needs it
  verification_needed    a person must start the verification, make a new form link, or renew a lapsed one
  verification_pending   a form is out and the provider's answer is awaited
  verification_unknown   the verification could not be read
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.transactions.payments.order_verification_state import FORM_OUT_STATES, VerificationState

type PaymentAccountContext = Literal["corporate", "private"]
type PaymentsReadiness = Literal["unavailable", "no_account", "ready", "verification_needed", "verification_pending", "verification_unknown"]
type VerificationStep = Literal["verify", "new_link", "renew", "open_form", "none"]
"""The one thing a person can do about the verification now: the button's job."""

PAYMENTS_READINESS: tuple[PaymentsReadiness, ...] = (
  "unavailable",
  "no_account",
  "ready",
  "verification_needed",
  "verification_pending",
  "verification_unknown",
)

_STEP: dict[VerificationState, VerificationStep] = {
  "not_started": "verify",
  "form_open": "new_link",
  "awaiting_signatory": "new_link",
  "link_expired": "new_link",
  "expiring": "renew",
  "expired": "renew",
  "valid": "none",
}


def verification_required_for(context: PaymentAccountContext) -> bool:
  """Whether a payment from an account in this context waits for the company's verification. The corporate context only, exactly the
  signing gate (order_signing): whether a private-context payment (an enskild firma on the owner's private agreement) needs one is the
  provider's open question, and until it is answered such a payment is tried without it."""
  return context == "corporate"


def verification_readiness(state: VerificationState | None) -> PaymentsReadiness:
  """The verification alone: verified (valid, or expiring, which still pays), a form out, or a person's step. None is a verification
  that could not be read."""
  if state is None:
    return "verification_unknown"
  if state in ("valid", "expiring"):
    return "ready"
  return "verification_pending" if state in FORM_OUT_STATES else "verification_needed"


def payments_readiness(*, available: bool, accounts: Sequence[Mapping[str, Any]], verification: Mapping[str, Any] | None) -> PaymentsReadiness:
  """The company's readiness from what availability and the verification read answer. `accounts` ({payable, account_context}) is every
  account the company has or the one a payment leaves from: the verification counts only when a payable account among them needs it."""
  if not available:
    return "unavailable"
  payable = [account for account in accounts if account["payable"]]
  if not payable:
    return "no_account"
  if not any(verification_required_for(account["account_context"]) for account in payable):
    return "ready"
  return verification_readiness(verification["state"] if verification else None)


def verification_step(state: VerificationState, *, form_at_hand: bool = False) -> VerificationStep:
  """The step by state. A form opened in this sitting (its link at hand) is opened again; one opened elsewhere, one handed to a
  firmatecknare (its link may be lost, and the 24 hours would hold the company), or a dead link gets a fresh link; a lapsed or lapsing
  verification is renewed; none at all is started."""
  return "open_form" if form_at_hand and state in FORM_OUT_STATES else _STEP[state]
