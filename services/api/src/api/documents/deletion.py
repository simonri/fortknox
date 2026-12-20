"""Which records hold a document so it may not be deleted (port of src/lib/documents/deletion.ts, ported early by
documents.api.01): the one rule shared by deleteDocument (the server) and the Arkiv record's offer, so the two cannot
disagree. BFL 7 kap 2 §: a document tied to a verifikat is räkenskapsinformation; the underlag of a registered supplier
invoice or utlägg, the file or received Peppol XML of a booked inbox item, and a bank transaction's underlag are held
the same way, each with its own Swedish sentence (the structured error's message_sv, word for word). A BankID signing
request that covers it (as the document signed, its signed copy or its evidence package) holds it while open, or once
someone has signed it: a signature is evidence and the signed original is kept (BFL 7 kap for an årsredovisning).
Cancelling an unsigned request releases it; the guard on signing_requests is the backstop (migration 20261025200000).
An inbox item never booked or converted does not pin: its files can still go, and the item goes with them when they
were all it carried (inbox_items_left_empty).
"""

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.documents import repository

type DocumentDeleteBlock = Literal["verifikat", "supplier_invoice", "expense_claim", "booked_inbox_item", "bank_transaction", "signing_request"]
type DocumentDeleteRefusalCode = Literal[
  "DOC_DELETE_LINKED",
  "DOC_DELETE_SUPPLIER_INVOICE_UNDERLAG",
  "DOC_DELETE_EXPENSE_CLAIM_UNDERLAG",
  "DOC_DELETE_BOOKED_INBOX_ITEM",
  "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION",
  "SIGNING_DOCUMENT_IN_USE",
]


@dataclass(frozen=True, slots=True)
class DocumentDeleteRefusal:
  block: DocumentDeleteBlock
  code: DocumentDeleteRefusalCode
  # The Swedish sentence shown to the person; the same text as the code's message_sv.
  message: str


@dataclass(frozen=True, slots=True)
class DocumentDeletePins:
  # A supplier invoice has it as its underlag (supplier_invoices.document_id, ON DELETE SET NULL).
  supplier_invoice: bool = False
  # An expense claim (utlägg) has it as its underlag (expense_claims.document_id, ON DELETE SET NULL).
  expense_claim: bool = False
  # A bank transaction has it as its underlag (transactions.document_id, ON DELETE RESTRICT).
  bank_transaction: bool = False
  # Inbox items that carry it, as their file or as the received Peppol XML (channel_context.peppol_xml_document_id).
  # The refusal needs only the two created_* columns; read_document_delete_pins() also reads what
  # inbox_items_left_empty() needs (id, document_id, peppol_xml_document_id, matched_transaction_id).
  inbox_items: list[dict[str, Any]] = field(default_factory=list)
  # A signing request covers it and is open, or has a signature (lib/signing).
  signing_request: bool = False


DOCUMENT_DELETE_REFUSALS: dict[DocumentDeleteBlock, tuple[DocumentDeleteRefusalCode, str]] = {
  "verifikat": (
    "DOC_DELETE_LINKED",
    "Underlaget är knutet till en verifikation och utgör räkenskapsinformation enligt Bokföringslagen 7 kap 2§. Räkenskapsinformation ska bevaras i minst 7 år och får inte raderas. Använd \"Ersätt med ny version\" om underlaget behöver korrigeras.",  # noqa: E501
  ),
  "supplier_invoice": (
    "DOC_DELETE_SUPPLIER_INVOICE_UNDERLAG",
    "Underlaget hör till en registrerad leverantörsfaktura och utgör räkenskapsinformation enligt Bokföringslagen (5 kap 6-7 §§ och 7 kap). Det ska bevaras i minst 7 år och får inte raderas så länge leverantörsfakturan finns kvar.",  # noqa: E501
  ),
  "expense_claim": (
    "DOC_DELETE_EXPENSE_CLAIM_UNDERLAG",
    "Underlaget hör till ett registrerat utlägg och utgör räkenskapsinformation enligt Bokföringslagen (5 kap 6-7 §§ och 7 kap). Det ska bevaras i minst 7 år och får inte raderas så länge utlägget finns kvar.",  # noqa: E501
  ),
  "booked_inbox_item": (
    "DOC_DELETE_BOOKED_INBOX_ITEM",
    "Underlaget hör till en mottagen faktura som redan har bokförts eller blivit en leverantörsfaktura. Det utgör räkenskapsinformation enligt Bokföringslagen 7 kap och ska bevaras i minst 7 år i det skick det togs emot, så det får inte raderas.",  # noqa: E501
  ),
  "bank_transaction": (
    "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION",
    "Underlaget är kopplat till en banktransaktion och kan inte tas bort. Koppla bort det från transaktionen först.",
  ),
  "signing_request": (
    "SIGNING_DOCUMENT_IN_USE",
    "Dokumentet ingår i en signering. Avbryt signeringen först; ett signerat dokument sparas och kan inte tas bort.",
  ),
}


def _refusal(block: DocumentDeleteBlock) -> DocumentDeleteRefusal:
  code, message = DOCUMENT_DELETE_REFUSALS[block]
  return DocumentDeleteRefusal(block=block, code=code, message=message)


def can_delete_document(doc: dict[str, Any]) -> bool:
  """Tied to no verifikat: neither the entry link nor a line link."""
  return not doc.get("journal_entry_id") and not doc.get("journal_entry_line_id")


def document_delete_refusal(doc: dict[str, Any], pins: DocumentDeletePins) -> DocumentDeleteRefusal | None:
  """Why the document may not be deleted, or None. A verifikat link answers first, whatever else holds it."""
  if not can_delete_document(doc):
    return _refusal("verifikat")
  if pins.supplier_invoice:
    return _refusal("supplier_invoice")
  if pins.expense_claim:
    return _refusal("expense_claim")
  if any(i.get("created_journal_entry_id") is not None or i.get("created_supplier_invoice_id") is not None for i in pins.inbox_items):
    return _refusal("booked_inbox_item")
  if pins.bank_transaction:
    return _refusal("bank_transaction")
  if pins.signing_request:
    return _refusal("signing_request")
  return None


def offers_document_delete(doc: dict[str, Any], pins: DocumentDeletePins) -> bool:
  """The Arkiv record's delete offer: exactly "the server would take it"."""
  return document_delete_refusal(doc, pins) is None


def inbox_items_left_empty(document_id: UUID | str, items: list[dict[str, Any]]) -> list[str]:
  """The inbox items that deleting the document leaves with nothing to stand for, so they go with it (crm#1565).
  invoice_inbox_items.document_id is ON DELETE SET NULL: without this the item stayed in Behöver dig with its old reading
  (supplier, amount) and no underlag. An item goes only when this document is every file it carries (its file and its
  received Peppol XML) and it was never booked, converted or matched to a bank transaction. An item read without its
  id and files is never taken."""
  target = str(document_id)
  ids: dict[str, None] = {}
  for item in items:
    if not item.get("id") or "document_id" not in item:
      continue
    if (
      item.get("created_journal_entry_id") is not None or item.get("created_supplier_invoice_id") is not None or item.get("matched_transaction_id") is not None
    ):
      continue
    files = [str(f) for f in (item["document_id"], item.get("peppol_xml_document_id")) if f is not None]
    if all(f == target for f in files):
      ids[str(item["id"])] = None
  return list(ids)


_INBOX_PIN_COLUMNS = (
  "id, document_id, matched_transaction_id, created_journal_entry_id, created_supplier_invoice_id,"
  + " channel_context->>'peppol_xml_document_id' AS peppol_xml_document_id"
)


async def read_document_delete_pins(session: AsyncSession, company_id: UUID | str, document_id: UUID | str) -> DocumentDeletePins:
  """Every pin, scoped to the company, the received Peppol XML included. Raises with the SQLSTATE when a pin cannot be
  read (dbError(error, null): the driver's message kept verbatim)."""
  params = {"c": str(company_id), "d": str(document_id)}
  reads = [
    "SELECT id FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid) LIMIT 1",
    "SELECT id FROM expense_claims WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid) LIMIT 1",
    "SELECT id FROM transactions WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid) LIMIT 1",
    f"""
      SELECT {_INBOX_PIN_COLUMNS} FROM invoice_inbox_items
      WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid)
    """,
    f"""
      SELECT {_INBOX_PIN_COLUMNS} FROM invoice_inbox_items
      WHERE company_id = CAST(:c AS uuid) AND channel_context->>'peppol_xml_document_id' = CAST(:d AS text)
    """,
    """
      SELECT id, status FROM signing_requests
      WHERE company_id = CAST(:c AS uuid)
        AND (
          document_id = CAST(CAST(:d AS text) AS uuid)
          OR signed_document_id = CAST(CAST(:d AS text) AS uuid)
          OR evidence_document_id = CAST(CAST(:d AS text) AS uuid)
        )
    """,
  ]
  results = [await repository.fetch(session, sql, params) for sql in reads]
  for r in results:
    if r.error is not None:
      raise db_error(r.error, None)
  supplier_invoice, expense_claim, bank_transaction, inbox_file, inbox_xml, signing = results
  signing_request = any(r["status"] == "open" for r in signing.rows)
  closed = [str(r["id"]) for r in signing.rows if r["status"] != "open"]
  if not signing_request and closed:
    signed = await repository.fetch(
      session,
      """
        SELECT id FROM signing_request_signers
        WHERE company_id = CAST(:c AS uuid) AND signing_request_id = ANY(CAST(:ids AS uuid[])) AND status = 'signed'
        LIMIT 1
      """,
      {"c": str(company_id), "ids": closed},
    )
    if signed.error is not None:
      raise db_error(signed.error, None)
    signing_request = len(signed.rows) > 0
  return DocumentDeletePins(
    supplier_invoice=len(supplier_invoice.rows) > 0,
    expense_claim=len(expense_claim.rows) > 0,
    bank_transaction=len(bank_transaction.rows) > 0,
    inbox_items=[dict(r) for r in [*inbox_file.rows, *inbox_xml.rows]],
    signing_request=signing_request,
  )
