"""The transition to K3 (BFNAR 2012:1 kap. 35) as data and voucher lines (src/lib/bokslut/k3-transition/transition.ts). Pure.

Supported is the mindre företag route: the transition date is the first day of the first K3 year (35.7 andra stycket) and the
comparatives are not restated (ÅRL 3 kap. 5 § fjärde stycket; the årsredovisning notes the lack of comparability). The opening
balance is made a K3 balance sheet by one voucher in that year, dated its first day, against equity (35.11), so no locked or
closed year is touched:
  - the opening deferred tax (K3 kap. 29 at the transition), presented net on 2240 or 1370 (29.32), unless the 35.27 relief is
    used;
  - the adjustments the company states for the other principles that differ (35.8-35.10), each a balance sheet account and an
    amount.
The component split (35.18) books nothing (asset_transition_split_rows.py)."""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.closing.asset_disposal import voucher_line
from api.closing.asset_register import is_own_development_account
from api.closing.deferred_tax_rules import DEFERRED_TAX_ASSET_ACCOUNT, DEFERRED_TAX_EXPENSE_ACCOUNT, DEFERRED_TAX_LIABILITY_ACCOUNT
from api.common.zod import js_trim
from api.money import round_ore

# The relief rules of 35.21-35.29 and 35.34 a company may apply (35.27, deferred tax, is its own choice), with the wording the
# 35.31 note uses.
K3_RELIEF_RULES: dict[str, str] = {
  "35.21": "Finansiella tillgångar och skulder som enligt K3 skulle ha tagits bort från balansräkningen redovisas fram till avyttring eller reglering (punkt 35.21).",  # noqa: E501
  "35.22": "Koncernbidrag som inte redovisats som bokslutsdisposition har inte klassificerats om (punkt 35.22).",
  "35.23": "Indirekta tillverkningskostnader har inte räknats in i anskaffningsvärdet för tillgångar från före övergången (punkt 35.23).",
  "35.24": "Rörelseförvärv före övergången har inte räknats om enligt kapitel 19 (punkt 35.24).",
  "35.25": "Kapitel 26 har inte tillämpats på egetkapitalinstrument som tilldelats före övergången (punkt 35.25).",
  "35.26": "Ackumulerade omräkningsdifferenser har bestämts till noll vid övergången (punkt 35.26).",
  "35.28": "Finansiella leasingavtal som tidigare redovisats som operationella har värderats till det återstående värdet enligt avtalet (punkt 35.28).",
  "35.29": "Utgifter för nedmontering, bortforsling och återställande har beräknats vid tidpunkten för övergång (punkt 35.29).",
  "35.34": "Andelar i dotter-, intresse- och gemensamt styrda företag har tagits upp till det redovisade värdet i föregående årsredovisning (punkt 35.34).",
}

K3_RELIEF_RULE_CODES: tuple[str, ...] = tuple(K3_RELIEF_RULES)

TRANSITION_DESCRIPTION = "Övergång till K3 (BFNAR 2012:1 kap. 35)"

_ZERO = Decimal(0)


def adjustment_errors(adjustments: Sequence[Mapping[str, Any]]) -> list[str]:
  """Why the adjustments ({account_number, amount, description}) cannot be booked, one Swedish sentence each."""
  errors: list[str] = []
  for adjustment in adjustments:
    account = adjustment["account_number"]
    if refusal := _account_refusal(account):
      errors.append(f"Konto {account}: {refusal}")
    if not round_ore(adjustment["amount"]):
      errors.append(f"Konto {account}: ange ett belopp.")
    if not js_trim(adjustment["description"]):
      errors.append(f"Konto {account}: beskriv justeringen.")
  return errors


def _account_refusal(account: str) -> str | None:
  if not re.fullmatch(r"[12][0-9]{3}", account):
    return "en övergångsjustering bokförs på balansräkningens konton (klass 1 och 2)."
  if account.startswith("20"):
    return "eget kapital är motkontot. Ange tillgången eller skulden som ändras."
  if account in (DEFERRED_TAX_LIABILITY_ACCOUNT, DEFERRED_TAX_ASSET_ACCOUNT):
    return "den uppskjutna skatten vid övergången beräknas här och bokförs av sig själv."
  if is_own_development_account(account):
    # K3 35.16: development expensed in earlier financial reports may never be capitalised at the transition. A K2 company has
    # nothing on 101x (BFNAR 2016:10 punkt 10.4), so any adjustment there is that.
    return (
      "utgifter för internt upparbetade immateriella anläggningstillgångar som kostnadsförts i tidigare finansiella rapporter "
      + "får inte tas upp som tillgång vid övergången (K3 punkt 35.16)."
    )
  return None


def transition_lines(*, equity_account: str, adjustments: Sequence[Mapping[str, Any]], deferred_tax_lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The transition voucher's lines: each adjustment (+ debit / - credit) against the equity account, and the opening deferred
  tax lines (deferred_tax_posting), whose result line is taken against equity instead (35.11, not 29.22)."""
  lines = [
    {**line, "account_number": equity_account, "line_description": "Uppskjuten skatt vid övergången till K3"}
    if line["account_number"] == DEFERRED_TAX_EXPENSE_ACCOUNT
    else {**line}
    for line in deferred_tax_lines
  ]
  for adjustment in adjustments:
    amount, description = round_ore(adjustment["amount"]), js_trim(adjustment["description"])
    debit, credit = max(_ZERO, amount), max(_ZERO, -amount)
    lines += [
      voucher_line(adjustment["account_number"], description, debit=debit, credit=credit),
      voucher_line(equity_account, description, debit=credit, credit=debit),
    ]
  return lines
