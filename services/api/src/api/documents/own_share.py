"""Port of src/lib/documents/inbox-extraction/own-share.ts: a document that lists amounts for several parties
(crm#1831), such as a capital call with a row per investor or a cost split between companies.

The reading took the sum for all parties as totals.total, so the inbox showed the whole fund's request as what this
one company was to pay. Three layers, the same shape as email_date_context.py: the system prompt gets a static rule
(on such a document "total" is the receiving company's own row and the sum for everyone goes in
totals.documentTotal), the instruction names the receiving company so the model can tell which row is its own, and
code then holds the model to its own answer: an amount it marked as the sum for all parties is never also the
company's total.

The code check never changes a receipt, an invoice or a credit note total, and does nothing when the model gave no
documentTotal, which is every reading stored before the field existed.
"""

import re
from typing import Any

from api.common.js_error import js_slice
from api.common.js_json import js_string
from api.common.js_regex import js_re

# The system prompt's rule for a document with a row per party. Static, so the prompt stays one cacheable text; the
# company itself rides in the instruction (own_company_instruction).
OWN_SHARE_RULE = "".join(
  [
    "a few documents list amounts for several named parties, a row for each and a sum for all of them: ",
    "a capital call or drawdown notice listing every investor, a cost or reimbursement split between several companies. ",
    'On such a document "total" is ONLY the amount printed for the receiving company itself ',
    "(the instruction names the receiving company when it is known; otherwise it is the party the document is addressed to), ",
    'and the sum for all parties goes in totals.documentTotal, never in "total", "subtotal" or prominentAmounts. ',
    'When the document does not print an amount for the receiving company, or its row cannot be told apart, leave "total" null ',
    "and still give documentTotal: never work an amount out yourself. ",
    'A capital call or drawdown notice is documentKind "other", never "supplier_invoice". ',
    "documentTotal is null on every document that concerns one party only, which is nearly every invoice and receipt: ",
    "several line items, several VAT rates or several deliveries on one invoice do NOT make it a document for several parties.",
  ]
)

# A company name is the customer's text, not ours: one line, bounded, quoted.
MAX_NAME_LENGTH = 200

# \p{Cc}: C0 controls, DEL and C1 controls.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
# JS /\D/g without the u flag: anything but an ASCII digit.
_NON_DIGIT = re.compile(r"[^0-9]")


def _clean_line(value: str | None, max_length: int) -> str | None:
  if not value:
    return None
  line = js_slice(js_re(r"\s+").sub(" ", _CONTROL.sub(" ", value)).strip(" "), max_length)
  return line or None


def own_company_instruction(own: dict[str, Any] | None) -> str | None:
  """The line placed before the extraction instruction that names the receiving company, or None when neither its
  name nor its organisation number is known, which leaves the request byte for byte as it was."""
  name = _clean_line((own or {}).get("name"), MAX_NAME_LENGTH)
  org_digits = _NON_DIGIT.sub("", (own or {}).get("orgNumber") or "")[:12]
  if not name and not org_digits:
    return None
  parts: list[str] = []
  if name:
    parts.append(f"name {js_string(name)}")
  if org_digits:
    parts.append(f"organisation number {org_digits}")
  return "".join(
    [
      f"The receiving company, whose books this document goes into, quoted as data: {', '.join(parts)}. ",
      "Use this only to recognise which party on the document is the receiving company ",
      "(the supplier rule and the several parties rule), never as a field value.",
    ]
  )


_SINGLE_PARTY_KINDS = frozenset({"receipt", "supplier_invoice", "credit_note"})


def keep_own_share_as_total(data: dict[str, Any]) -> dict[str, Any]:
  """Never present the sum for all parties as this company's total.

  The model puts the document-wide sum in totals.documentTotal. When the same figure also sits in totals.total (read
  there directly, or promoted from the single prominent amount), the total is cleared: an empty TOTALT the user or an
  agent fills in, instead of another party's money in the books. The document-wide sum stays in documentTotal, so
  nothing read is lost.

  A receipt, an invoice and a credit note keep their total whatever the model said: there a documentTotal equal to
  the total is only the total said twice, and it is dropped. Pure: the input comes back unchanged or a copy is made."""
  totals = data["totals"]
  document_total = totals.get("documentTotal")
  if document_total is None:
    return data
  total = totals.get("total")
  if total is None or total != document_total:
    return data
  document_kind = data.get("documentKind")
  if document_kind is not None and document_kind in _SINGLE_PARTY_KINDS:
    return {**data, "totals": {**totals, "documentTotal": None}}
  return {**data, "totals": {**totals, "total": None}, "totalSource": None}
