"""Why a link between a bank row and what it pays was made (src/lib/links/link-basis.ts, bookkeeping.api.17).

Ported early in part: RULE_LINK_BASES by documents.delta.02 for the inbox bank match (RULINGS 1), pinned by
tests/parity/documents (bank_match_values), and scopeFreeLinkBasisColumns by bookkeeping.delta.28 for the underlag
anchors, and link_basis_for_reconciliation_method by reconciliation.delta.04. The owner ports the rest of the file.
"""

from typing import Any, Literal, TypedDict

type RuleLinkBasis = Literal["rule_ocr_reference", "rule_amount_date", "rule_counterparty"]

RULE_LINK_BASES: tuple[RuleLinkBasis, ...] = ("rule_ocr_reference", "rule_amount_date", "rule_counterparty")

type ScopeFreeLinkBasis = Literal["system_derived", "import_carried_over"] | RuleLinkBasis


class LinkBasisColumns(TypedDict):
  link_basis: str | None
  link_evidence: dict[str, Any] | None


def scope_free_link_basis_columns(door: ScopeFreeLinkBasis, evidence: dict[str, Any] | None = None) -> LinkBasisColumns:
  """scopeFreeLinkBasisColumns: the {link_basis, link_evidence} columns for code that cannot read the request scope, the
  ledger kernel. Only bases that hold whoever approved the write; the approving operation is not recorded on them."""
  return {"link_basis": door, "link_evidence": evidence or None}


def link_basis_for_reconciliation_method(method: str | None) -> Literal["rule_ocr_reference", "user_confirmed", "rule_amount_date"]:
  """linkBasisForReconciliationMethod: the reconciliation matcher's methods as link bases. auto_reference matched an OCR
  or reference token, the others matched amount and date."""
  if method == "auto_reference":
    return "rule_ocr_reference"
  if method == "manual":
    return "user_confirmed"
  return "rule_amount_date"
