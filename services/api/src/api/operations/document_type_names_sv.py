"""A document type's name as Dokument shows it in Swedish, for the approval card. Accounted's server read arkiv.types from
messages/sv.json, which the API image does not carry. A copy of apps/web/src/messages/sv.json, held to it by
tests/operations/test_document_operations.py."""

UNTYPED_SV = "Utan typ"
"""arkiv.folder_untyped."""

DOC_TYPE_NAMES_SV: dict[str, str] = {
  "supplier_invoice": "Leverantörsfaktura",
  "receipt": "Kvitto",
  "credit_note": "Kreditfaktura",
  "customer_invoice": "Kundfaktura",
  "bank_statement": "Kontoutdrag",
  "tax_account_statement": "Skattekontoutdrag",
  "agreement.lease": "Leasingavtal",
  "agreement.loan": "Låneavtal",
  "agreement.rental": "Hyresavtal",
  "agreement.insurance": "Försäkringsbrev",
  "agreement.employment": "Anställningsavtal",
  "agreement.shareholder": "Aktieägaravtal",
  "agreement.investment": "Investeringsavtal",
  "agreement.customer": "Kundavtal",
  "agreement.subscription": "Abonnemang",
  "agreement.other": "Annat avtal",
  "registration.bolagsverket": "Registreringsbevis",
  "filing.bolagsverket": "Anmälan till Bolagsverket",
  "decision.skatteverket": "Beslut från Skatteverket",
  "minutes.board": "Styrelseprotokoll",
  "minutes.agm": "Stämmoprotokoll",
  "share_subscription_list": "Teckningslista",
  "annual_report": "Årsredovisning",
  "other": "Övrigt",
}


def swedish_type_name(doc_type: str | None) -> str:
  return DOC_TYPE_NAMES_SV.get(doc_type, doc_type) if doc_type else UNTYPED_SV
