"""Whether a verifikat clears a receivable or a payable (port of src/lib/bookkeeping/invoice-clearing.ts)."""

from collections.abc import Iterable

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role

_CLEARING_GROUPS = tuple(resolve_account_role(PINNED_JURISDICTION, role)[0:3] for role in ("accounts_receivable", "accounts_payable"))
"""The receivables and payables ledgers: the account groups of the company's kundfordringar and leverantörsskulder roles
(151x and 244x in BAS). An invoice's clearing, never a counterpart's habit."""


def is_clearing_account(account: str) -> bool:
  """An account in the receivables or the payables group."""
  return len(account) == 4 and account.startswith(_CLEARING_GROUPS)


def clears_an_invoice(accounts: Iterable[str]) -> bool:
  """Whether a verifikat clears a receivable or a payable at all: one line on such an account is enough. Its other side is
  an invoice's, so it says how a debt was settled, not how the counterparty is booked. Replayed for the next bank row it
  would be a clearing with no invoice behind it.

  One answer for everything that reads a counterparty's habit off a posted verifikat: the bank-link learner teaches
  nothing from one, and no earlier booking of this kind is a precedent."""
  return any(is_clearing_account(account) for account in accounts)
