"""Everything linked to one verifikat, each link with its recorded basis: the read side of link basis (port of
src/lib/links/voucher-links.ts). Read-only, additive to the voucher reads that already show links to agents
(gnubok_get_record, v1 GET journal-entries/{id}).

  bank_transaction          a bank row whose verifikat link points here, through its own pointer or a voucher link
                            (samlingsverifikat, 1:N split, residual)
  document                  an underlag on the verifikat
  invoice_payment           a customer payment booked on it
  supplier_invoice_payment  a supplier payment booked on it
  ledger_settlement         a live settlement of it against other verifikat

basis and evidence are what the writer recorded; None on a link written before 2026-10-16 or by a writer that does not
stamp yet: not recorded, never guessed here.
"""

from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.link_basis import LinkBasis, LinkEvidence, read_link_basis
from api.bookkeeping.rows import pg_row
from api.common.zod import uuid

# At most this many links of one kind: a samlingsverifikat can carry hundreds of bank rows.
MAX_VOUCHER_LINKS_PER_KIND = 100

type VoucherLinkKind = Literal["bank_transaction", "document", "invoice_payment", "supplier_invoice_payment", "ledger_settlement"]

type _Id = Annotated[str, uuid()] | None


class VoucherLink(BaseModel):
  kind: VoucherLinkKind
  transaction_id: _Id = Field(description="The bank row, for bank_transaction and for a payment matched from one.")
  via: Literal["pointer", "voucher_link"] | None = Field(
    description="bank_transaction only: the row's own pointer, or a voucher link (samlingsverifikat, split, residual)."
  )
  document_id: _Id
  invoice_id: _Id
  invoice_payment_id: _Id
  supplier_invoice_id: _Id
  supplier_invoice_payment_id: _Id
  settlement_id: _Id
  basis: LinkBasis | None = Field(
    description=(
      "Why the link exists, as recorded when it was made: user_confirmed, user_created, rule_ocr_reference, rule_amount_date, "
      + "rule_counterparty, agent_proposed_user_approved, agent_autonomous_within_grant (reserved), client_asserted, import_carried_over, "
      + "system_derived. Null when not recorded (links before 2026-10-16)."
    )
  )
  evidence: LinkEvidence | None = Field(description="What the writer saw: rule_id, reference, score, receipt_id, pending_operation_id, source_system.")


# The identifiers a link can have, in the compact form's order.
_IDENTIFIERS = (
  "transaction_id",
  "via",
  "document_id",
  "invoice_id",
  "invoice_payment_id",
  "supplier_invoice_id",
  "supplier_invoice_payment_id",
  "settlement_id",
)


def _link(kind: VoucherLinkKind, fields: Mapping[str, Any], row: Mapping[str, Any]) -> VoucherLink:
  recorded = read_link_basis(row)
  return VoucherLink(kind=kind, **{key: fields.get(key) for key in _IDENTIFIERS}, basis=recorded.basis, evidence=recorded.evidence)


async def get_voucher_links(session: AsyncSession, company_id: UUID | str, journal_entry_id: str) -> list[VoucherLink]:
  """getVoucherLinks: the links of one verifikat with their basis. The caller has already read the verifikat for this
  company; every read here is company-scoped too. Raises on a failed read, so a caller can tell "unknown" from "none"."""

  async def rows(sql: str) -> list[dict[str, Any]]:
    params = {"c": str(company_id), "e": journal_entry_id, "cap": MAX_VOUCHER_LINKS_PER_KIND}
    return [pg_row(row) for row in (await session.execute(text(f"{sql} LIMIT :cap"), params)).mappings()]

  scope = "WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:e AS uuid)"
  pointers = await rows(f"SELECT id, link_basis, link_evidence FROM transactions {scope} ORDER BY date")
  junction = await rows(f"SELECT transaction_id, link_basis, link_evidence FROM transaction_voucher_links {scope} ORDER BY created_at")
  documents = await rows(f"SELECT id, link_basis, link_evidence FROM document_attachments {scope} ORDER BY created_at")
  payments = await rows(f"SELECT id, invoice_id, transaction_id, link_basis, link_evidence FROM invoice_payments {scope} ORDER BY created_at")
  supplier_payments = await rows(
    f"SELECT id, supplier_invoice_id, transaction_id, link_basis, link_evidence FROM supplier_invoice_payments {scope} ORDER BY created_at"
  )
  settlements = await rows(f"SELECT settlement_id, link_basis, link_evidence FROM account_reconciliation_settlements {scope} AND undone_at IS NULL")

  return [
    *(_link("bank_transaction", {"transaction_id": row["id"], "via": "pointer"}, row) for row in pointers),
    *(_link("bank_transaction", {"transaction_id": row["transaction_id"], "via": "voucher_link"}, row) for row in junction),
    *(_link("document", {"document_id": row["id"]}, row) for row in documents),
    *(
      _link("invoice_payment", {"invoice_payment_id": row["id"], "invoice_id": row["invoice_id"], "transaction_id": row["transaction_id"]}, row)
      for row in payments
    ),
    *(
      _link(
        "supplier_invoice_payment",
        {
          "supplier_invoice_payment_id": row["id"],
          "supplier_invoice_id": row["supplier_invoice_id"],
          "transaction_id": row["transaction_id"],
        },
        row,
      )
      for row in supplier_payments
    ),
    *(_link("ledger_settlement", {"settlement_id": row["settlement_id"]}, row) for row in settlements),
  ]


def to_compact_links(links: list[VoucherLink]) -> list[dict[str, Any]]:
  """toCompactLinks: the compact form for MCP reads, the identifiers a link has, its basis (None kept: "not recorded" is
  an answer) and its evidence when there is some. Every identifier keeps its qualified name."""
  return [
    {
      "kind": link.kind,
      **{key: value for key in _IDENTIFIERS if (value := getattr(link, key)) is not None},
      "basis": link.basis,
      **({"evidence": link.evidence} if link.evidence else {}),
    }
    for link in links
  ]
