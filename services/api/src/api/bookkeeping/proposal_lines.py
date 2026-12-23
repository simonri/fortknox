"""The proposal lines the review shows and the hand-off of those lines into the manual booking form ("Ändra rader", Ny
verifikation, Bokför från mall): port of src/lib/bookkeeping/proposal-lines.ts.

The lines themselves come from the server (POST /bookkeeping/proposal-preview, api.bookkeeping.proposal_preview), built
by the mapping builders and the line assembly the booking posts with. This module only converts them.

A proposal line is {side: 'debet'|'kredit', account, amount, settlement?} with `settlement` present only on the
bank/settlement leg (the money side). The prefill stamps currency metadata on that leg, and swaps in the transaction's
resolved cash account when the leg is any cash ledger: the same contract as the engine's apply_settlement_account. A
learned non-cash money leg (1510, 2440, 2890) is never rewritten. Form lines are JournalEntryForm's FormLine (amount
strings).
"""

import math
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from api.accounts import service as currency
from api.bookkeeping.bank_leg import is_cash_ledger
from api.common.js_json import js_number
from api.companies.entity_type import template_account_for_form
from api.money import round_ore_double, to_double
from api.skatteverket.service import template_skattekonto_account


def _to_fixed_2(x: float) -> str:
  """JS `Number.prototype.toFixed(2)`: the double's exact value rounded half up to 2 decimals (the larger n on a
  tie), the sign written separately; -0 prints as 0.00, |x| >= 1e21 as String(x)."""
  if not math.isfinite(x) or abs(x) >= 1e21:
    return js_number(x)
  text_ = str(Decimal(abs(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
  return f"-{text_}" if x < 0 else text_


def resolve_template_accounts_for_entity(template: Mapping[str, Any], entity_type: str | None, skattekonto_account: str | None = None) -> dict[str, str | None]:
  """A static template's accounts for the company's entity type, the substitution build_mapping_result_from_template
  makes before booking: {debitAccount, creditAccount}. With the company's skattekonto account, a template's 1630 becomes
  that account (2012 for an enskild firma that runs it there, PH 175), as at booking."""

  def for_company(account: str | None) -> str | None:
    return template_skattekonto_account(account, skattekonto_account) if account else account

  debit, credit = template.get("debit_account"), template.get("credit_account")
  if entity_type:
    debit = template_account_for_form(entity_type, debit, template.get("debit_account_ab"))  # type: ignore[arg-type]
    credit = template_account_for_form(entity_type, credit, template.get("credit_account_ab"))  # type: ignore[arg-type]
  return {"debitAccount": for_company(debit), "creditAccount": for_company(credit)}


def proposal_lines_to_form_lines(lines: Sequence[Mapping[str, Any]], opts: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
  """Proposal lines as JournalEntryForm prefill rows, the same hand-off shape the library templates produce.

  opts: settlementAccount (the resolved cash account: replaces the settlement leg's account when that leg is a cash
  ledger, the 1930 default or the 19xx ledger a template was learned on), currency, foreignAmount, exchangeRate
  (currency metadata on the money leg only), lineDescription (radtext for every line but the bank leg, the moms and
  reverse-charge basis legs too: what the money was for, in the words the review used), settlementLineDescription
  (radtext for the money leg when it lands on the bank: the bank text a bank row opens with).
  """
  opts = opts or {}
  settlement_account = opts.get("settlementAccount")
  line_description = opts.get("lineDescription")
  settlement_line_description = opts.get("settlementLineDescription")
  currency_meta = currency.build_currency_metadata(opts.get("currency"), opts.get("foreignAmount"), opts.get("exchangeRate"))

  out: list[dict[str, Any]] = []
  for line in lines:
    amount_str = _to_fixed_2(round_ore_double(to_double(line["amount"])))
    is_settlement = line.get("settlement") is True
    account = settlement_account if is_settlement and settlement_account and is_cash_ledger(line["account"]) else line["account"]
    # The bank text only on a money leg that lands on the bank: a learned non-cash leg (1510, 2440, 2890) is not the
    # bank account.
    description = settlement_line_description if is_settlement and is_cash_ledger(account) else line_description
    row: dict[str, Any] = {
      "account_number": account,
      "debit_amount": amount_str if line["side"] == "debet" else "",
      "credit_amount": amount_str if line["side"] == "kredit" else "",
      "line_description": description if description is not None else "",
    }
    if is_settlement:
      row.update(currency_meta)
    out.append(row)
  return out
