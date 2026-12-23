"""Supplier debt rows on a split bank row (port of src/lib/bookkeeping/supplier-debt-lines.ts, crm#1954): one outgoing
bank row pays several supplier invoices at once, some registered in the leverantörsreskontra here and some registered in
the bookkeeping the company kept before. A company that moved in with SIE files has those older invoices only as part of
the 2440 balance the import brought (SIE carries no reskontra), so they have no supplier_invoices row to allocate.

The rest of the row is then a debit on that supplier debt, not a bank cost: the skuld was booked with the invoice in the
old system, and so was its moms, so a debt row books no VAT. It is not a fee either, so it may be larger than the
invoices. The invoices plus the fees plus the debt rows equal the bank row (payout_fee_lines.payout_bank_amount).

One builder for both sides of the bank row: match_transaction_batch hands supplier_debt_lines() to match_batch_allocate
as p_debt_lines, and the preview (api.invoices.batch_allocation_preview) projects the same rows. match_batch_allocate
checks every row again.
"""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, TypedDict

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.js_error import js_slice
from api.common.zod import compile_js_regex, js_trim
from api.money import round_ore, sum_ore

SUPPLIER_DEBT_DEFAULT_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "accounts_payable")
"""The account a debt row starts on: the accounts_payable role's account (2440 Leverantörsskulder)."""

SUPPLIER_DEBT_DESCRIPTION_MAX = 100
"""A debt row's text on the verifikat is cut to this length."""

SUPPLIER_DEBT_DEFAULT_DESCRIPTION = "Leverantörsskuld från tidigare bokföring"
"""The line text when the request gives none (match_batch_allocate's own default)."""

# The group of the accounts_payable role's account: 2440, 2448 Ej reskontraförda leverantörsskulder and their kin.
_SUPPLIER_DEBT_GROUP = SUPPLIER_DEBT_DEFAULT_ACCOUNT[0:3]
_ACCOUNT_NUMBER = compile_js_regex(ACCOUNT_NUMBER_RE)


class SupplierDebtLine(TypedDict):
  """One debt row as match_batch_allocate takes it (p_debt_lines) and books it."""

  account: str
  amount: Decimal
  description: str


def is_supplier_debt_account(account: Any) -> bool:
  """isSupplierDebtAccount: a four-digit account in the supplier debt group. Whether it is active is the chart's answer."""
  return isinstance(account, str) and _ACCOUNT_NUMBER.search(account) is not None and account.startswith(_SUPPLIER_DEBT_GROUP)


def _debt_field(debt: Any, key: str) -> Any:
  return debt.get(key) if isinstance(debt, Mapping) else getattr(debt, key, None)


def supplier_debt_lines(debts: Iterable[Any] | None) -> list[SupplierDebtLine]:
  """supplierDebtLines: the rows as the verifikat carries them: öre-rounded amounts, the default text where none is
  given."""
  return [
    {
      "account": _debt_field(debt, "account"),
      "amount": round_ore(_debt_field(debt, "amount")),
      "description": js_slice(js_trim(_debt_field(debt, "description") or "") or SUPPLIER_DEBT_DEFAULT_DESCRIPTION, SUPPLIER_DEBT_DESCRIPTION_MAX),
    }
    for debt in debts or ()
  ]


def supplier_debt_total(debts: Iterable[Any] | None) -> Decimal:
  """supplierDebtTotal: the debt rows together, rounded once."""
  return sum_ore([round_ore(_debt_field(debt, "amount")) for debt in debts or ()])
