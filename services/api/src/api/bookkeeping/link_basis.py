"""Why a link between a bank row and what it pays was made (src/lib/links/link-basis.ts, bookkeeping.api.17).

Ported early in part: RULE_LINK_BASES by documents.delta.02 for the inbox bank match (RULINGS 1), pinned by
tests/parity/documents (bank_match_values), and scopeFreeLinkBasisColumns by bookkeeping.delta.28 for the underlag
anchors. The owner ports the rest of the file.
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
