"""The account role vocabulary: what a posting or a report means by an account, independent of any country's chart
(port of src/lib/bookkeeping/account-roles/roles.ts, ledger.api.09).

A call site asks for a role ("the receivables account") instead of spelling a chart number, and the company's
jurisdiction pack answers with its account (api.accounts.account_roles). Sweden is pack one, with the BAS defaults in
se_bas.py; another country supplies its own accounts for the same roles.

Ids are neutral English snake_case and stable: a role may be added, never renamed or given another meaning, because
packs, tests and (later) the posting port and its booking proposals key on them. A role belongs here only when a call
site needs it; per-rate VAT roles name the rate, so a pack supplies the rates its country has and leaves the others
out. A role for a Swedish scheme (rot_rut_receivable) is SE-only the same way: the SE pack answers it and any other
pack omits it.
"""

from collections.abc import Mapping
from typing import Any, Literal, get_args

type AccountRole = Literal[
  # The bank account a payment settles on when nothing names a specific one.
  "bank",
  # Trade receivables from customers: the customer ledger's control account.
  "accounts_receivable",
  # Trade payables to suppliers: the supplier ledger's control account.
  "accounts_payable",
  # Output VAT on domestic sales at 25 %.
  "output_vat_25",
  # Output VAT on domestic sales at 12 %.
  "output_vat_12",
  # Output VAT on domestic sales at 6 %.
  "output_vat_6",
  # Deductible input VAT charged by suppliers.
  "input_vat",
  # The clearing account a VAT period's net is moved to; credit is VAT to pay.
  "vat_settlement",
  # Net VAT the tax authority owes the company back (a refund period).
  "vat_receivable",
  # Rounding differences: minor-unit and whole-unit rounding on payments and filings.
  "rounding",
  # Advances received from customers: a liability to refund or offset against a later invoice.
  "customer_advances",
  # Fees a bank or payment provider charges for moving money: bank charges, card acquiring, a payment provider's fee
  # withheld from its payout.
  "payment_fees",
  # Exchange-rate gains on operating receivables and payables (not on financial items).
  "operating_fx_gain",
  # Exchange-rate losses on operating receivables and payables (not on financial items).
  "operating_fx_loss",
  # Input VAT the buyer self-assesses on a reverse-charge acquisition from abroad (EU or third country).
  "input_vat_reverse_charge_foreign",
  # Input VAT the buyer self-assesses on a domestic reverse-charge purchase.
  "input_vat_reverse_charge_domestic",
  # SE-only: the tax authority's share of a ROT/RUT invoice (fakturamodellen), a receivable until the payout clears
  # it. A pack without the scheme leaves the role out, and resolve_account_role refuses it there
  # (ACCOUNT_ROLE_NOT_IN_PACK) instead of borrowing the BAS number.
  "rot_rut_receivable",
  # Sales to consumers in other EU countries taxed there through the EU's one-stop shop (OSS): declared in the OSS
  # return, never in the domestic VAT return.
  "oss_sales",
  # Output VAT owed to other EU countries through the one-stop shop (OSS).
  "oss_output_vat",
  # Sales of goods shipped to a customer outside the EU: an export, no domestic VAT.
  "export_goods_sales",
  # Per diem for a business trip abroad paid within the tax-free allowance: a payroll cost outside gross pay.
  "foreign_per_diem_tax_free",
  # The part of a foreign per diem above the tax-free allowance: taxed as pay.
  "foreign_per_diem_taxable",
  # Interest a customer owes for paying an invoice late (dröjsmålsränta), charged on a räntefaktura: financial income
  # on a short-term receivable, no supply and no VAT.
  "late_payment_interest_income",
]

ACCOUNT_ROLES: tuple[AccountRole, ...] = get_args(AccountRole.__value__)

# One pack's answer per role. A role the pack has no account for is absent.
type AccountRoleAccounts = Mapping[AccountRole, str]

_ROLE_SET: frozenset[str] = frozenset(ACCOUNT_ROLES)


def is_account_role(value: Any) -> bool:
  return isinstance(value, str) and value in _ROLE_SET
