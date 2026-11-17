"""Account classification aligned with BAS 2026 (ports of src/lib/bookkeeping/account-classifier.ts and
account-classifier-heuristic.ts).

The server classifier consults the BAS chart first and falls back to the group heuristic. Class-8 groups are subtle:
80/81/82/83/87/88 are intäkter (revenue), 84/89 kostnader (expense). The legacy heuristic defaulted everything not in
83/84 to expense, which silently misclassified dividends, capital gains and bokslutsdispositioner.
"""

from typing import TypedDict

from api.accounts.bas_reference import get_bas_reference
from api.accounts.bas_types import BASAccountType, NormalBalance


class ClassifiedAccount(TypedDict):
  account_type: BASAccountType
  normal_balance: NormalBalance


# StrWhiteSpaceChar: what parseInt skips before the number.
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def js_parse_int(text: str) -> int | None:
  """parseInt(text, 10): leading whitespace and one sign skipped, then the leading ASCII digits; None for NaN."""
  rest = text.lstrip(_JS_SPACE)
  sign = 1
  if rest[:1] in ("+", "-"):
    sign = -1 if rest[0] == "-" else 1
    rest = rest[1:]
  end = 0
  while end < len(rest) and rest[end] in "0123456789":
    end += 1
  return sign * int(rest[:end]) if end else None


def classify_account_heuristic(account_number: str) -> ClassifiedAccount:
  """The group-based BAS 2026 classification. Pure, no data."""
  cls = js_parse_int(account_number[:1])
  group = js_parse_int(account_number[:2])

  match cls:
    case 1:
      return {"account_type": "asset", "normal_balance": "debit"}
    case 2:
      if group == 20:
        return {"account_type": "equity", "normal_balance": "credit"}
      if group == 21:
        return {"account_type": "untaxed_reserves", "normal_balance": "credit"}
      return {"account_type": "liability", "normal_balance": "credit"}
    case 3:
      return {"account_type": "revenue", "normal_balance": "credit"}
    case 4 | 5 | 6 | 7:
      return {"account_type": "expense", "normal_balance": "debit"}
    case 8:
      if group is not None and 80 <= group <= 83:
        return {"account_type": "revenue", "normal_balance": "credit"}
      if group == 84:
        return {"account_type": "expense", "normal_balance": "debit"}
      if group == 85:
        return {"account_type": "revenue", "normal_balance": "credit"}
      if group == 86:
        return {"account_type": "expense", "normal_balance": "debit"}
      if group in (87, 88):
        return {"account_type": "revenue", "normal_balance": "credit"}
      if group == 89:
        return {"account_type": "expense", "normal_balance": "debit"}
      return {"account_type": "expense", "normal_balance": "debit"}
    case _:
      return {"account_type": "expense", "normal_balance": "debit"}


def classify_account(account_number: str) -> ClassifiedAccount:
  """A BAS number's account_type and normal_balance: the BAS reference entry when there is one, else the heuristic."""
  ref = get_bas_reference(account_number)
  if ref:
    return {"account_type": ref["account_type"], "normal_balance": ref["normal_balance"]}
  return classify_account_heuristic(account_number)
