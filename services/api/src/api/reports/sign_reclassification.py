"""Sign-based balance sheet reclassification (src/lib/reports/sign-reclassification.ts, value stub until reports.api.07).

Tax settlement and VAT accounts routinely carry the opposite economic balance from their BAS class: a skattekonto (1630)
with a credit balance is money owed to Skatteverket, and a momsavräkningskonto (2641) with a debit balance is money owed
back by it. ÅRL 3 kap. and K2 present a post by the substance of its balance. These rules are the one source for every
statutory report that presents a balance sheet: the K2 årsredovisning (api.annual_report.ixbrl.k2_mapper) and the INK2R
räkenskapsschema. Only the table is shared; each consumer applies it with its own arithmetic (exact öre there, truncated
kronor here). Labels and warnings stay Swedish: they surface on Skatteverket and Bolagsverket forms.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from api.money import Number, to_double
from api.reports.income_definitions import AccountRange

type SignReclassificationId = Literal["tax_account_credit_to_liability", "tax_liability_debit_to_receivable", "vat_liability_debit_to_receivable"]


@dataclass(frozen=True)
class SignReclassificationRule:
  id: SignReclassificationId
  # Orientation the source post is normally presented in.
  balance: Literal["debit", "credit"]
  ranges: tuple[AccountRange, ...]
  # 'net': the accounts in range settle as one unit against Skatteverket, so reclassify only when their combined balance
  # deviates. 'deviating_rows': the accounts are economically independent (a momsfordran must not net away a
  # skattekontoskuld), so each deviating account is reclassified on its own.
  mode: Literal["net", "deviating_rows"]
  warning: str


SIGN_RECLASSIFICATION_RULES: tuple[SignReclassificationRule, ...] = (
  SignReclassificationRule(
    "tax_account_credit_to_liability",
    "debit",
    (AccountRange("1630", "1659"),),
    "deviating_rows",
    "Skatte- och momsfordringskonton 1630-1659 har ett nettokreditsaldo och har därför redovisats som skatteskuld.",
  ),
  SignReclassificationRule(
    "tax_liability_debit_to_receivable",
    "credit",
    (AccountRange("2500", "2599"),),
    "net",
    "Skatteskuldkonton 2500-2599 har ett nettodebetsaldo och har därför redovisats som övrig fordran.",
  ),
  SignReclassificationRule(
    "vat_liability_debit_to_receivable",
    "credit",
    (AccountRange("2610", "2659"),),
    "net",
    "Momsavräkningskonton 2610-2659 har ett nettodebetsaldo och har därför redovisats som övrig fordran.",
  ),
)

# Half an öre: below this a balance is float noise, not a real deviation.
_DEVIATION_THRESHOLD = 0.005


def is_in_ranges(account_number: str, ranges: Iterable[AccountRange]) -> bool:
  return any(start <= account_number <= end for start, end in ranges)


def select_reclassified_accounts(rule: SignReclassificationRule, balances: Mapping[str, Number]) -> list[str]:
  """Accounts whose balances must move from the rule's source post to its target post, given debit-positive raw ledger
  balances (debit less credit). For `net` the moved rows sum to the deviating net, since every account in range moves."""
  sign = 1 if rule.balance == "debit" else -1
  in_range = [(account, sign * to_double(balance)) for account, balance in balances.items() if is_in_ranges(account, rule.ranges)]
  if rule.mode == "deviating_rows":
    return [account for account, oriented in in_range if oriented < -_DEVIATION_THRESHOLD]
  net = 0.0
  for _, oriented in in_range:
    net += oriented
  if net >= -_DEVIATION_THRESHOLD:
    return []
  return [account for account, oriented in in_range if abs(oriented) > _DEVIATION_THRESHOLD]
