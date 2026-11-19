"""Classify HOW a bank/feed transaction moved (its payment rail) and derive the clean display title (port of
src/lib/transactions/transaction-method.ts, ported early by banking.api.08 for the ingest pipeline).

Swedish bank feeds embed the channel in the description text itself ("Vercel Jul Överföring via internet"). This
module both classifies the trailing phrase into a structured method AND strips it off the working title. Precedence
(most trustworthy first): an explicit method from the source, the trailing Swedish channel phrase, a leading pattern,
the ISO 20022 bank transaction code (subfamily, then family), a keyword scan over the raw code strings, and MCC
presence (6011 = ATM). The title is never emptied, and a strip that would leave a trailing scope adjective ("Egen
insättning") is skipped. Pure and side-effect free. The regexes are the TS's, compiled with JS semantics (js_re).
"""

import re
from collections.abc import Mapping
from typing import Any, TypedDict

from api.common.js_regex import js_re
from api.common.shared_types import TransactionMethod
from api.common.zod import js_trim


class ClassifiedTransactionMethod(TypedDict):
  method: TransactionMethod | None
  # Description with the trailing channel phrase stripped; equals the description when no phrase matched or when
  # stripping would empty the title.
  displayTitle: str


_ESCAPE = re.compile(r"[.*+?^${}()|[\]\\]")


def _escape_reg_exp(s: str) -> str:
  return _ESCAPE.sub(lambda m: "\\" + m.group(0), s)


# Trailing channel phrases, checked in order: first match wins, so longer / more specific variants precede their
# substrings. The bare "lön" sits last: it is the riskiest token.
TRAILING_PHRASES: tuple[tuple[str, TransactionMethod], ...] = (
  ("kortköp/uttag", "card"),
  ("kortköp", "card"),
  ("kortbetalning", "card"),
  ("webbköp", "card"),
  ("bg-bet. via internet", "bankgiro"),
  ("bg-bet via internet", "bankgiro"),
  ("bg-betalning", "bankgiro"),
  ("bg betalning", "bankgiro"),
  ("bgmax", "bankgiro"),
  ("bg-inb", "bankgiro"),
  ("bankgiro", "bankgiro"),
  ("bg-bet.", "bankgiro"),
  ("bg-bet", "bankgiro"),
  ("pg-betalning", "plusgiro"),
  ("pg betalning", "plusgiro"),
  ("plusgiro", "plusgiro"),
  ("europabetalning", "international"),
  ("utlandsbetalning", "international"),
  ("löneinsättning", "salary"),
  ("lönebetalning", "salary"),
  ("löneutbetalning", "salary"),
  ("e-faktura", "e_invoice"),
  ("efaktura", "e_invoice"),
  ("swish-betalning", "swish"),
  ("swish betalning", "swish"),
  ("swish", "swish"),
  ("autogirobetalning", "autogiro"),
  ("autogiro", "autogiro"),
  ("pris betalning", "fee"),
  ("prisbetalning", "fee"),
  ("avgift", "fee"),
  ("insättningsränta", "interest"),
  ("ränta", "interest"),
  ("kontantinsättning", "deposit"),
  ("insättning", "deposit"),
  ("bankomatuttag", "withdrawal"),
  ("kontantuttag", "withdrawal"),
  ("uttag", "withdrawal"),
  ("överföring via internet", "transfer"),
  ("överföring via mobil", "transfer"),
  ("överföring via app", "transfer"),
  ("överföring inom banken", "transfer"),
  ("överföring inom bank", "transfer"),
  ("överföring mellan konton", "transfer"),
  ("direktöverföring", "transfer"),
  ("direktbetalning", "transfer"),
  ("internetbetalning", "transfer"),
  ("mobilbetalning", "transfer"),
  ("överföring", "transfer"),
  ("lön", "salary"),
)

# Anchored at the end, preceded by start-of-string or whitespace so a phrase inside a word never matches.
_TRAILING_PHRASE_RULES = tuple((method, js_re(f"(?:^|\\s){_escape_reg_exp(phrase)}\\s*$", "i")) for phrase, method in TRAILING_PHRASES)

# Leading patterns: classification signal only, never stripped.
_LEADING_RULES: tuple[tuple[re.Pattern[str], TransactionMethod], ...] = ((js_re("^swish (?:till|från)(?:\\s|$)", "i"), "swish"),)

# Possessive/scope adjectives whose meaning depends on the noun after them: when the stripped title would END in one
# of these, the strip is skipped (the method classification still applies).
ADJECTIVE_GUARD = frozenset(("egen", "eget", "egna", "privat", "privata", "intern", "interna", "extern", "externa"))

# ISO 20022 External Bank Transaction Codes, keyed by DOMAIN/FAMILY.
ISO_FAMILY_METHODS: dict[str, TransactionMethod] = {
  "PMNT/RCDT": "transfer",
  "PMNT/ICDT": "transfer",
  "PMNT/CCRD": "card",
  "PMNT/MCRD": "card",
  "PMNT/RDDT": "autogiro",
  "PMNT/IDDT": "autogiro",
  "PMNT/CWDL": "withdrawal",
  "PMNT/CAJT": "adjustment",
}

# Subfamily refinements that beat the family default.
ISO_SUBFAMILY_METHODS: dict[str, TransactionMethod] = {"SALA": "salary", "XBCT": "international", "ESCT": "international"}

# Keyword -> method over raw code strings (covers proprietary formats). Card before withdrawal: Swedish banks send the
# combined "Kortköp/uttag" as the code description for ordinary card purchases.
_CODE_KEYWORD_METHODS: tuple[tuple[re.Pattern[str], TransactionMethod], ...] = (
  (js_re("SWISH", "i"), "swish"),
  (js_re("AUTOGIRO", "i"), "autogiro"),
  (js_re("INTRST|INTEREST|RÄNTA|RANTA", "i"), "interest"),
  (js_re("\\bFEE\\b|CHRG|CHARGE|AVGIFT", "i"), "fee"),
  (js_re("\\bCARD\\b|KORT|\\bPOS\\b", "i"), "card"),
  (js_re("ATM|CASH.?WDL|WITHDRAW|UTTAG", "i"), "withdrawal"),
  (js_re("SALA|SALARY|\\bLÖN\\b|\\bLON\\b", "i"), "salary"),
)

_CODE_SPLIT = js_re("[/\\-_.\\s]+")
_WS_RUN = js_re("\\s+")


def _method_from_codes(codes: list[str]) -> TransactionMethod | None:
  # Two passes so a subfamily refinement on EITHER code beats a family match on the other.
  parts_list = [[p for p in _CODE_SPLIT.split(raw.upper()) if p] for raw in codes]
  for parts in parts_list:
    if len(parts) >= 3 and parts[2] in ISO_SUBFAMILY_METHODS:
      return ISO_SUBFAMILY_METHODS[parts[2]]
  for parts in parts_list:
    if len(parts) >= 2:
      family = ISO_FAMILY_METHODS.get(f"{parts[0]}/{parts[1]}")
      if family:
        return family
  for raw in codes:
    for pattern, method in _CODE_KEYWORD_METHODS:
      if pattern.search(raw):
        return method
  return None


def classify_transaction_method(input_: Mapping[str, Any]) -> ClassifiedTransactionMethod:
  """classifyTransactionMethod over `{description, bankTransactionCode?, proprietaryBankTransactionCode?, mccCode?,
  explicitMethod?}`: the method (None when nothing classifies) and the display title."""
  raw_description = input_.get("description")
  description = js_trim(raw_description if raw_description is not None else "")

  phrase_method: TransactionMethod | None = None
  display_title = description
  for method, pattern in _TRAILING_PHRASE_RULES:
    if pattern.search(description):
      phrase_method = method
      stripped = js_trim(pattern.sub("", description, count=1))
      words = [w for w in _WS_RUN.split(stripped.lower()) if w]
      last_word = words[-1] if words else None
      if len(stripped) > 0 and (not last_word or last_word not in ADJECTIVE_GUARD):
        display_title = stripped
      break

  leading_method: TransactionMethod | None = None
  for pattern, method in _LEADING_RULES:
    if pattern.search(description):
      leading_method = method
      break

  codes = [c for c in (input_.get("bankTransactionCode"), input_.get("proprietaryBankTransactionCode")) if isinstance(c, str) and len(js_trim(c)) > 0]

  mcc = input_.get("mccCode")
  mcc_method: TransactionMethod | None = None
  if mcc is not None:
    mcc_method = "withdrawal" if (not isinstance(mcc, bool) and isinstance(mcc, int | float) and mcc == 6011) else "card"

  method: TransactionMethod | None = input_.get("explicitMethod")
  for candidate in (phrase_method, leading_method):
    if method is None:
      method = candidate
  if method is None:
    method = _method_from_codes(codes)
  if method is None:
    method = mcc_method
  return {"method": method, "displayTitle": display_title}
