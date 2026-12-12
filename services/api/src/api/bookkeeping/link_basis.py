"""Why a link between a bank row and what it pays was made (src/lib/links/link-basis.ts, bookkeeping.api.17).

Typed value stub, ported early by documents.delta.02 for the inbox bank match (RULINGS 1): RULE_LINK_BASES only, the
TS value, pinned by tests/parity/documents (bank_match_values). The owner ports the rest of the file.
"""

from typing import Literal

type RuleLinkBasis = Literal["rule_ocr_reference", "rule_amount_date", "rule_counterparty"]

RULE_LINK_BASES: tuple[RuleLinkBasis, ...] = ("rule_ocr_reference", "rule_amount_date", "rule_counterparty")
