"""Why a link between a bank row and what it pays was made (src/lib/links/link-basis.ts, bookkeeping.api.17).

Typed value stub, ported early by documents.delta.02 for the inbox bank match (RULINGS 1): RULE_LINK_BASES only, the
TS value, pinned by tests/parity/documents (bank_match_values), and link_basis_for_reconciliation_method, body ported
ahead by reconciliation.delta.04. The owner ports the rest of the file.
"""

from typing import Literal

type RuleLinkBasis = Literal["rule_ocr_reference", "rule_amount_date", "rule_counterparty"]

RULE_LINK_BASES: tuple[RuleLinkBasis, ...] = ("rule_ocr_reference", "rule_amount_date", "rule_counterparty")


def link_basis_for_reconciliation_method(method: str | None) -> Literal["rule_ocr_reference", "user_confirmed", "rule_amount_date"]:
  """linkBasisForReconciliationMethod: the reconciliation matcher's methods as link bases. auto_reference matched an OCR
  or reference token, the others matched amount and date."""
  if method == "auto_reference":
    return "rule_ocr_reference"
  if method == "manual":
    return "user_confirmed"
  return "rule_amount_date"
