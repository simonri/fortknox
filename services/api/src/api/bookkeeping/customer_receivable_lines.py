"""Customer receivable rows on a split bank row (port of src/lib/bookkeeping/customer-receivable-lines.ts): the customer
side of the supplier debt rows (api.bookkeeping.supplier_debt_lines). One incoming bank row pays several customer
invoices at once, some issued here and some in the bookkeeping the company kept before. A Bankgirot deposit is the usual
case. A company that moved in with SIE files has those older invoices only as part of the 1510 balance the import brought
(SIE carries no reskontra), so they have no invoices row to allocate.

The rest of the row is then a credit on that receivable: the fordran was booked with the invoice in the old system, and
so was its moms, so a receivable row books no VAT. It is not a fee either, so it may be larger than the invoices. The
invoices less the fees plus the receivable rows equal the bank row (payout_bank_amount, payout_fee_lines).

The batch match hands customer_receivable_lines() to match_batch_allocate as its debt lines, and its preview projects the
same rows. match_batch_allocate checks every row again.
"""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, TypedDict

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.js_error import js_slice
from api.common.zod import compile_js_regex, js_trim
from api.money import round_ore, sum_ore

CUSTOMER_RECEIVABLE_DEFAULT_ACCOUNT: str = resolve_account_role(PINNED_JURISDICTION, "accounts_receivable")
"""The account a receivable row starts on: the accounts_receivable role's account (1510 Kundfordringar)."""

CUSTOMER_RECEIVABLE_DESCRIPTION_MAX = 100
"""A receivable row's text on the verifikat is cut to this length."""

CUSTOMER_RECEIVABLE_DEFAULT_DESCRIPTION = "Kundfordran från tidigare bokföring"
"""The line text when the request gives none (match_batch_allocate's own default)."""

_CUSTOMER_RECEIVABLE_GROUP = CUSTOMER_RECEIVABLE_DEFAULT_ACCOUNT[0:3]
_ACCOUNT_NUMBER = compile_js_regex(ACCOUNT_NUMBER_RE)


class CustomerReceivableLine(TypedDict):
  """One receivable row as match_batch_allocate takes it and books it: the supplier debt row's shape."""

  account: str
  amount: Decimal
  description: str


def is_customer_receivable_account(account: Any) -> bool:
  """A four-digit account in the customer receivable group (151x). Whether it is active is the chart's answer."""
  return isinstance(account, str) and _ACCOUNT_NUMBER.search(account) is not None and account.startswith(_CUSTOMER_RECEIVABLE_GROUP)


def customer_receivable_lines(receivables: Iterable[Mapping[str, Any]] | None) -> list[CustomerReceivableLine]:
  """The rows ({account, amount, description?}) as the verifikat carries them: öre-rounded amounts, the default text
  where none is given."""
  return [
    {
      "account": receivable["account"],
      "amount": round_ore(receivable["amount"]),
      "description": js_slice(js_trim(receivable.get("description") or "") or CUSTOMER_RECEIVABLE_DEFAULT_DESCRIPTION, CUSTOMER_RECEIVABLE_DESCRIPTION_MAX),
    }
    for receivable in receivables or ()
  ]


def customer_receivable_total(receivables: Iterable[Mapping[str, Any]] | None) -> Decimal:
  """The receivable rows together, rounded once."""
  return sum_ore(round_ore(receivable["amount"]) for receivable in receivables or ())
