"""What is read the moment a document arrives, and what waits for a question (port of
src/lib/documents/extract/eager.ts). Eager: the fields the map needs to name, date and file a document; the fields
something acts on; and the fields that become company facts asked for again and again (who signs, share capital, what
the AGM decided). Everything else in a schema is the vocabulary of what an agent may ask a document later
(gnubok_ask_document), read from the text at that moment with a page and a quote, never pre-extracted. The record
underneath is the full text either way.
"""

from api.arkiv import service as arkiv
from api.documents.extract.acting import ACTING_FIELDS
from api.documents.extract.schemas import ExtractionSchemaDef

MAP_FIELDS: dict[str, list[str]] = {
  "receipt": ["merchant_name", "receipt_date", "total_amount", "currency"],
  "supplier_invoice": ["supplier_name", "invoice_number", "invoice_date", "due_date", "total_amount", "currency"],
  "credit_note": ["supplier_name", "credit_note_number", "credit_date", "total_amount", "currency"],
  "customer_invoice": ["customer_name", "invoice_number", "invoice_date", "total_amount", "currency"],
  "bank_statement": ["bank_name", "period_start", "period_end", "closing_balance", "currency"],
  "tax_account_statement": ["period_start", "period_end", "closing_balance"],
  "registration.bolagsverket": ["company_name", "issued_on", "registration_date"],
  "filing.bolagsverket": ["filing_type", "filed_on"],
  "decision.skatteverket": ["decision_type", "decision_date", "amount"],
  "minutes.board": ["meeting_date"],
  "minutes.agm": ["meeting_date", "meeting_kind"],
  "share_subscription_list": ["decision_date", "issuer_name"],
  "annual_report": ["fiscal_year_start", "fiscal_year_end", "signed_on"],
  "agreement.rental": ["premises_address", "signed_on"],
  "agreement.lease": ["object_description", "signed_on"],
  "agreement.loan": ["loan_number", "signed_on"],
  "agreement.subscription": ["service_description", "signed_on"],
  "agreement.insurance": ["policy_number", "cover_description", "signed_on"],
  "agreement.employment": ["role_title", "starts_on", "signed_on"],
  "agreement.shareholder": ["company_name", "adherence", "adhering_party_name", "adhering_party_org_number", "parties_summary", "effective_on", "signed_on"],
  "agreement.investment": ["adherence", "signed_on"],
  "agreement.customer": ["service_description", "signed_on"],
  "agreement.other": ["subject", "starts_on", "signed_on"],
  "generic": ["counterparty_name", "counterparty_org_number", "document_date", "total_amount", "currency", "key_terms"],
}

# Facts about the company itself are asked for again and again: read them at once. Agreement facts beyond the acting
# ones wait for a question.
FACTS_EAGER_TYPES = {
  "registration.bolagsverket",
  "decision.skatteverket",
  "filing.bolagsverket",
  "minutes.board",
  "minutes.agm",
  "share_subscription_list",
  "annual_report",
}


def eager_fields(schema_type: str) -> set[str]:
  names = {*MAP_FIELDS.get(schema_type, []), *ACTING_FIELDS.get(schema_type, [])}
  if schema_type in FACTS_EAGER_TYPES:
    for m in arkiv.FIELD_PREDICATES.get(schema_type, []):
      for f in (m["field"], m.get("validFromField"), m.get("validToField")):
        if f:
          names.add(f)
  return names


def eager_schema(definition: ExtractionSchemaDef) -> ExtractionSchemaDef:
  """The schema with only its eager fields: what the two readings are asked for on arrival."""
  eager = eager_fields(definition["schemaType"])
  return {**definition, "fields": [f for f in definition["fields"] if f["name"] in eager]}
