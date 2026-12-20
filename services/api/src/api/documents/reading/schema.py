"""The DocumentReading (types.py) as a pydantic schema, for the v1 contract and its OpenAPI document
(src/lib/documents/reading/schema.ts). The response is not validated against it: it documents what resolve.py
returns."""

from pydantic import BaseModel, ConfigDict, Field

from api.documents.inbox_kind import InboxDocumentKind
from api.documents.intake_sources import IntakeSourceId
from api.documents.reading.types import Corroboration, EvidenceLevel, ReadingNote, ReadingSource


class ReadingFieldModel[T](BaseModel):
  """One field of the reading: its value and where it came from (the TS `field()` helper)."""

  value: T | None = Field(description="Null only when a person cleared a value a reading had.")
  source: ReadingSource
  evidence: EvidenceLevel
  page: int | None = Field(default=None, description="1-based page, when a reading located the value.")
  quote: str | None = Field(default=None, description="The text the value was read from, verbatim.")
  corroborated_by: list[Corroboration] | None = Field(default=None, description="On a stark field: what agrees with it.")


class VatBreakdownEntry(BaseModel):
  vat_category_rate: float = Field(description="BT-119, percent.")
  vat_category_taxable_amount: float = Field(description="BT-116.")
  vat_category_tax_amount: float = Field(description="BT-117.")
  vat_category_code: str | None = Field(default=None, description="BT-118 (S, Z, E, AE, K, G, O): structured doors only.")


class InvoiceLine(BaseModel):
  invoice_line_identifier: str | None = Field(description="BT-126.")
  item_name: str = Field(description="BT-153.")
  invoiced_quantity: float = Field(description="BT-129.")
  item_net_price: float | None = Field(description="BT-146.")
  invoice_line_net_amount: float = Field(description="BT-131.")
  invoiced_item_vat_category_code: str | None = Field(description="BT-151.")
  invoiced_item_vat_rate: float | None = Field(description="BT-152, percent.")


_StringField = ReadingFieldModel[str]
_NumberField = ReadingFieldModel[float]
_KindField = ReadingFieldModel[InboxDocumentKind]
_BreakdownField = ReadingFieldModel[list[VatBreakdownEntry]]
_LinesField = ReadingFieldModel[list[InvoiceLine]]


class DocumentReadingFields(BaseModel):
  """Only fields some source has a value for. Field names are EN 16931 business terms."""

  seller_name: _StringField | None = Field(default=None, description="BT-27 Seller name.")
  seller_legal_registration_identifier: _StringField | None = Field(default=None, description="BT-30: the organisationsnummer.")
  seller_vat_identifier: _StringField | None = Field(default=None, description="BT-31.")
  seller_country_code: _StringField | None = Field(
    default=None,
    description=(
      "BT-40, ISO 3166; from a model reading derived from the VAT identifier, or the address when a Swedish VAT identifier stands beside an address abroad."
    ),
  )
  document_type: _KindField | None = Field(default=None, description="BT-3's role in the inbox kinds, decided by the inbox's kind rule.")
  invoice_type_code: _StringField | None = Field(default=None, description="BT-3 (380, 381, ...): structured doors only.")
  invoice_number: _StringField | None = Field(default=None, description="BT-1.")
  invoice_issue_date: _StringField | None = Field(default=None, description="BT-2, YYYY-MM-DD.")
  payment_due_date: _StringField | None = Field(default=None, description="BT-9, YYYY-MM-DD.")
  invoice_currency_code: _StringField | None = Field(default=None, description="BT-5, ISO 4217.")
  amount_due_for_payment: _NumberField | None = Field(default=None, description="BT-115: total less prepaid (a receipt: paid). Below zero on a credit note.")
  vat_breakdown: _BreakdownField | None = Field(default=None, description="BG-23, one row per rate.")
  remittance_information: _StringField | None = Field(default=None, description="BT-83: the OCR or payment reference.")
  payment_account_bankgiro: _StringField | None = Field(default=None, description="BT-84 under BT-86 SE:BANKGIRO.")
  payment_account_plusgiro: _StringField | None = Field(default=None, description="BT-84 under BT-86 SE:PLUSGIRO.")
  payment_account_iban: _StringField | None = Field(default=None, description="BT-84 as an IBAN.")
  payment_service_provider_identifier: _StringField | None = Field(default=None, description="BT-86: the BIC beside the IBAN.")
  preceding_invoice_reference: _StringField | None = Field(default=None, description="BT-25: on a credit note, the invoice it credits.")
  invoice_lines: _LinesField | None = Field(default=None, description="BG-25: structured doors only.")


class DocumentReadingDoor(BaseModel):
  """How it arrived, as the door recorded it: never a reading of the document."""

  intake_source: IntakeSourceId | None
  sender: str | None = Field(description="The Peppol sender endpoint, the mailbox sender or the e-mail sender.")
  received_at: str | None


class DocumentReadingSchema(BaseModel):
  """One reading of the document. Precedence per field: person > xml > model > door. evidence: exakt (structured
  source), stark (machine reading something agrees with), trolig (machine reading alone), ditt_val (a person chose
  it)."""

  model_config = ConfigDict(title="DocumentReading")

  document_id: str | None = Field(json_schema_extra={"format": "uuid"})
  inbox_item_id: str | None = Field(json_schema_extra={"format": "uuid"})
  fields: DocumentReadingFields
  door: DocumentReadingDoor
  notes: list[ReadingNote]


__all__ = ["ReadingFieldModel", "DocumentReadingDoor", "DocumentReadingFields", "DocumentReadingSchema", "InvoiceLine", "VatBreakdownEntry"]
