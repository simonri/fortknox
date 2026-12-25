"""Sign-based balance sheet reclassification. Port of src/lib/reports/sign-reclassification.ts (reports.api.07), its real
body ported ahead by tax.api.01 for the INK2 engine.

Tax settlement and VAT accounts routinely carry the opposite economic balance from their BAS class: a skattekonto (1630)
with a credit balance is money owed to Skatteverket, and a momsavräkningskonto (2641) with a debit balance is money owed
back by Skatteverket. ÅRL 3 kap. and K2 present a post by the substance of its balance, so a negative asset is shown as a
liability and vice versa. A static BAS-range mapping cannot see that on its own.

These rules are the single source of truth for every statutory report that presents a balance sheet: the K2 iXBRL
årsredovisning and the INK2R räkenskapsschema (api.tax.ink2.engine). Only the rule table is shared. Each consumer applies it
with its own arithmetic, because the iXBRL path sums in exact öre while INK2R works in kronor and truncates per SFL 22 kap.
1 §.

Warnings stay Swedish: they surface on Skatteverket and Bolagsverket forms.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

SignReclassificationId = Literal["tax_account_credit_to_liability", "tax_liability_debit_to_receivable", "vat_liability_debit_to_receivable"]


@dataclass(frozen=True, slots=True)
class SignReclassificationRule:
  id: SignReclassificationId
  # Orientation the source post is normally presented in.
  balance: Literal["debit", "credit"]
  # (start, end), inclusive.
  ranges: tuple[tuple[str, str], ...]
  # `net`: the accounts in range settle as one unit against Skatteverket, so reclassify only when their combined balance
  # deviates. `deviating_rows`: the accounts are economically independent (a momsfordran must not net away a
  # skattekontoskuld), so each deviating account is reclassified on its own.
  mode: Literal["net", "deviating_rows"]
  warning: str


SIGN_RECLASSIFICATION_RULES: tuple[SignReclassificationRule, ...] = (
  SignReclassificationRule(
    id="tax_account_credit_to_liability",
    balance="debit",
    ranges=(("1630", "1659"),),
    mode="deviating_rows",
    warning="Skatte- och momsfordringskonton 1630-1659 har ett nettokreditsaldo och har därför redovisats som skatteskuld.",
  ),
  SignReclassificationRule(
    id="tax_liability_debit_to_receivable",
    balance="credit",
    ranges=(("2500", "2599"),),
    mode="net",
    warning="Skatteskuldkonton 2500-2599 har ett nettodebetsaldo och har därför redovisats som övrig fordran.",
  ),
  SignReclassificationRule(
    id="vat_liability_debit_to_receivable",
    balance="credit",
    ranges=(("2610", "2659"),),
    mode="net",
    warning="Momsavräkningskonton 2610-2659 har ett nettodebetsaldo och har därför redovisats som övrig fordran.",
  ),
)

# Half an öre: below this a balance is noise, not a real deviation.
_DEVIATION_THRESHOLD = Decimal("0.005")


def is_in_ranges(account_number: str, ranges: Sequence[tuple[str, str]]) -> bool:
  """Account numbers are strings and compare lexicographically within a class."""
  return any(start <= account_number <= end for start, end in ranges)


def select_reclassified_accounts(rule: SignReclassificationRule, balances: Mapping[str, Decimal]) -> list[str]:
  """Accounts whose balances must move from the rule's source post to its target post, given debit-positive raw ledger
  balances (debit - credit).

  Returns the accounts rather than an amount so a caller can relocate whole rows and keep its per-account breakdown
  consistent with the post totals. For `net` this is exact: the moved rows sum to the deviating net by definition, because
  every account in range moves together."""
  sign = 1 if rule.balance == "debit" else -1
  in_range = [(account, sign * balance) for account, balance in balances.items() if is_in_ranges(account, rule.ranges)]
  if rule.mode == "deviating_rows":
    return [account for account, oriented in in_range if oriented < -_DEVIATION_THRESHOLD]
  if sum((oriented for _, oriented in in_range), Decimal(0)) >= -_DEVIATION_THRESHOLD:
    return []
  return [account for account, oriented in in_range if abs(oriented) > _DEVIATION_THRESHOLD]
