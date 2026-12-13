"""One reading of a document: one canonical set of fields, each with where it came from and how far it can be trusted
(src/lib/documents/reading/types.ts, ported early by documents.api.05 from documents.api.06).

Today the fields of an underlag live in three places with two schemas: document_attachments.extracted_data (with the
model's own reading kept in model_reading once a person corrects it), invoice_inbox_items.extracted_data and, for a
received e-invoice, the parsed Peppol UBL. This package is the read side only: it stores nothing and resolves what is
already stored into one DocumentReading (resolve.py, loaded by load.py).

The field set is the field rule of 2026-09-27: a structured field only for what a machine acts on. Everything else on
the document stays raw text that an agent reads at question time (gnubok_ask_document). Field names are the EN 16931
business terms (READING_TERMS below names each one), checked against the Peppol BIS Billing 3.0 syntax pages.

Pure types and constants: no session, no I/O.
"""

from typing import Any, Literal, NotRequired, TypedDict, get_args

from api.documents.inbox_kind import InboxDocumentKind
from api.documents.intake_sources import IntakeSourceId

# Where a field's value came from:
#   - xml: a structured door, the parsed Peppol UBL (the sender's own data);
#   - vision: a model that was handed the file itself (a photo, a PDF);
#   - text: a model that was handed text only (a mail body);
#   - door: what the door recorded or declared with the item, not read off the document (the Peppol sender endpoint,
#     the +lev / +ver kind);
#   - person: a person's correction of the reading.
type ReadingSource = Literal["xml", "text", "vision", "door", "person"]
READING_SOURCES: tuple[ReadingSource, ...] = get_args(ReadingSource.__value__)

# The evidence level a person is shown (Exakt, Stark, Trolig, Ditt val), never the model's own confidence number:
#   - exakt: a structured source (xml);
#   - stark: a machine reading another source agrees with (corroborated_by);
#   - trolig: a machine reading nothing corroborates;
#   - ditt_val: a person chose it.
type EvidenceLevel = Literal["exakt", "stark", "trolig", "ditt_val"]
EVIDENCE_LEVELS: tuple[EvidenceLevel, ...] = get_args(EvidenceLevel.__value__)

# What made a machine reading Stark:
#   - second_reading: the document's Arkiv record, an independent extraction, read the same value;
#   - supplier_register: the matched supplier's card holds the same value;
#   - vat_identifier: a Swedish VAT number (SE + organisationsnummer + 01) and the organisationsnummer agree;
#   - vat_breakdown: the VAT breakdown adds up to the amount due;
#   - declared_kind: the kind declared with the item and the model's kind agree.
type Corroboration = Literal["second_reading", "supplier_register", "vat_identifier", "vat_breakdown", "declared_kind"]
CORROBORATIONS: tuple[Corroboration, ...] = get_args(Corroboration.__value__)


class ReadingField(TypedDict):
  # None only when a person cleared a value a reading had.
  value: Any
  source: ReadingSource
  evidence: EvidenceLevel
  # 1-based page the value stands on, when a reading located it.
  page: NotRequired[int]
  # The text the value was read from, verbatim, when a reading quoted it.
  quote: NotRequired[str]
  # Present on a Stark field: what agrees with it.
  corroborated_by: NotRequired[list[Corroboration]]


class ReadingVatBreakdownEntry(TypedDict):
  """One row of the VAT breakdown (BG-23)."""

  vat_category_rate: Any  # BT-119, percent
  vat_category_taxable_amount: Any  # BT-116
  vat_category_tax_amount: Any  # BT-117
  vat_category_code: NotRequired[str]  # BT-118 (UNCL5305: S, Z, E, AE, K, G, O), structured doors only


class ReadingInvoiceLine(TypedDict):
  """One invoice line (BG-25), structured doors only."""

  invoice_line_identifier: str | None  # BT-126
  item_name: str  # BT-153
  invoiced_quantity: Any  # BT-129
  item_net_price: Any  # BT-146
  invoice_line_net_amount: Any  # BT-131
  invoiced_item_vat_category_code: str | None  # BT-151
  invoiced_item_vat_rate: Any  # BT-152, percent


# The value type of every field (ReadingValues). Amounts are signed the way the inbox books them: a credit note's
# amounts are below zero, where a UBL CreditNote prints them positive and says CreditNote instead.
type ReadingFieldName = Literal[
  "seller_name",
  "seller_legal_registration_identifier",
  "seller_vat_identifier",
  "seller_country_code",
  "document_type",
  "invoice_type_code",
  "invoice_number",
  "invoice_issue_date",
  "payment_due_date",
  "invoice_currency_code",
  "amount_due_for_payment",
  "vat_breakdown",
  "remittance_information",
  "payment_account_bankgiro",
  "payment_account_plusgiro",
  "payment_account_iban",
  "payment_service_provider_identifier",
  "preceding_invoice_reference",
  "invoice_lines",
]

# ReadingFields: only the fields some source has a value for, by name.
type ReadingFields = dict[ReadingFieldName, ReadingField]


class ReadingTerm(TypedDict):
  term: str
  name: str


# The EN 16931 business term behind each field. `document_type` is the one field EN 16931 has no term for: it carries
# the role of BT-3 across the documents EN 16931 does not cover (a receipt), in the inbox's own kinds;
# `invoice_type_code` is BT-3 itself, from a structured door.
READING_TERMS: dict[ReadingFieldName, ReadingTerm] = {
  "seller_name": {"term": "BT-27", "name": "Seller name"},
  "seller_legal_registration_identifier": {"term": "BT-30", "name": "Seller legal registration identifier"},
  "seller_vat_identifier": {"term": "BT-31", "name": "Seller VAT identifier"},
  "seller_country_code": {"term": "BT-40", "name": "Seller country code"},
  "document_type": {"term": "BT-3", "name": "Invoice type code, widened to the inbox kinds"},
  "invoice_type_code": {"term": "BT-3", "name": "Invoice type code"},
  "invoice_number": {"term": "BT-1", "name": "Invoice number"},
  "invoice_issue_date": {"term": "BT-2", "name": "Invoice issue date"},
  "payment_due_date": {"term": "BT-9", "name": "Payment due date"},
  "invoice_currency_code": {"term": "BT-5", "name": "Invoice currency code"},
  "amount_due_for_payment": {"term": "BT-115", "name": "Amount due for payment"},
  "vat_breakdown": {"term": "BG-23", "name": "VAT breakdown"},
  "remittance_information": {"term": "BT-83", "name": "Remittance information"},
  "payment_account_bankgiro": {"term": "BT-84", "name": "Payment account identifier (BT-86 SE:BANKGIRO)"},
  "payment_account_plusgiro": {"term": "BT-84", "name": "Payment account identifier (BT-86 SE:PLUSGIRO)"},
  "payment_account_iban": {"term": "BT-84", "name": "Payment account identifier (IBAN)"},
  "payment_service_provider_identifier": {"term": "BT-86", "name": "Payment service provider identifier (the BIC)"},
  "preceding_invoice_reference": {"term": "BT-25", "name": "Preceding Invoice reference"},
  "invoice_lines": {"term": "BG-25", "name": "Invoice line"},
}

READING_FIELD_NAMES: tuple[ReadingFieldName, ...] = tuple(READING_TERMS)

# What a reader should know about the reading as a whole:
#   - origin_unknown: the document keeps no model reading to compare with, so a person's edit cannot be told from the
#     model's value; every value is attributed to the model;
#   - agent_reading: an agent supplied the reading (gnubok_set_inbox_extracted_data); it is attributed as a machine
#     reading, never as a person's choice;
#   - structured_source_missing: a Peppol item whose UBL could not be found; its values are attributed as an
#     unverified reading.
type ReadingNote = Literal["origin_unknown", "agent_reading", "structured_source_missing"]
READING_NOTES: tuple[ReadingNote, ...] = get_args(ReadingNote.__value__)


class ReadingDoor(TypedDict):
  """How the document arrived: what the door recorded, never a reading of the document."""

  intake_source: IntakeSourceId | None
  # The Peppol sender endpoint, the mailbox sender or the e-mail sender.
  sender: str | None
  received_at: str | None


class DocumentReading(TypedDict):
  document_id: str | None
  inbox_item_id: str | None
  # Only fields some source has a value for (or a person cleared).
  fields: ReadingFields
  door: ReadingDoor
  notes: list[ReadingNote]


__all__ = [
  "CORROBORATIONS",
  "EVIDENCE_LEVELS",
  "READING_FIELD_NAMES",
  "READING_NOTES",
  "READING_SOURCES",
  "READING_TERMS",
  "Corroboration",
  "DocumentReading",
  "EvidenceLevel",
  "InboxDocumentKind",
  "ReadingDoor",
  "ReadingField",
  "ReadingFieldName",
  "ReadingFields",
  "ReadingInvoiceLine",
  "ReadingNote",
  "ReadingSource",
  "ReadingVatBreakdownEntry",
]
