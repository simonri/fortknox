"""What a document is called and when it is from, read off its record (port of src/lib/arkiv/documents/title.ts). A photo is
"IMG_7485.jpg" to the file system and "Faktura Rollup-Kungen 215066768" to a person; the archive shows the second and keeps the
first. Titles are Swedish like agreement titles and deadlines: they are the company's own words for its documents, not
interface chrome."""

import re
from collections.abc import Mapping
from typing import Any, Final

from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.js_error import js_slice, js_str
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.documents.extract.fields import is_number

_AGREEMENT_NOUN: Final[dict[str, tuple[str, str]]] = {
  "agreement.rental": ("Hyresavtal", "landlord_name"),
  "agreement.lease": ("Leasingavtal", "lessor_name"),
  "agreement.loan": ("Låneavtal", "lender_name"),
  "agreement.subscription": ("Abonnemang", "provider_name"),
  "agreement.insurance": ("Försäkring", "insurer_name"),
  "agreement.employment": ("Anställningsavtal", "employee_name"),
  "agreement.shareholder": ("Aktieägaravtal", "company_name"),
  "agreement.investment": ("Investering", "investor_name"),
  "agreement.customer": ("Kundavtal", "customer_name"),
  "agreement.other": ("Avtal", "counterparty_name"),
}
"""The noun of each agreement type, and the field naming the other party."""

_MONEY_TYPES: Final = frozenset({"receipt", "supplier_invoice", "credit_note", "customer_invoice"})
"""Document types whose amount the Underlag reader reads as the document's amount."""

_DATE_FIELDS: Final[dict[str, tuple[str, ...]]] = {
  "receipt": ("receipt_date",),
  "supplier_invoice": ("invoice_date",),
  "credit_note": ("credit_date",),
  "customer_invoice": ("invoice_date",),
  "bank_statement": ("period_end",),
  "tax_account_statement": ("period_end",),
  "registration.bolagsverket": ("issued_on", "registration_date"),
  "filing.bolagsverket": ("filed_on",),
  "decision.skatteverket": ("decision_date",),
  "minutes.board": ("meeting_date",),
  "minutes.agm": ("meeting_date",),
  "share_subscription_list": ("decision_date",),
  "annual_report": ("signed_on", "fiscal_year_end"),
}
_OTHER_DATE_FIELDS: Final = ("signed_on", "starts_on", "effective_on", "document_date", "disbursed_on")

_EXTENSION = js_re(r"\.[a-zA-Z0-9]{2,5}$")
_CLAUSE_END = js_re(r"[.;:(]")
_BOLAGSVERKET = re.compile("bolagsverket", re.IGNORECASE | re.ASCII)
_ISO_DATE = js_re(ISO_DATE_RE)


def _settled(payload: Mapping[str, Any], *names: str) -> str | None:
  for name in names:
    stored = payload.get(name) or {}
    value = stored.get("normalized")
    if value is None:
      value = stored.get("value")
    if value is not None and (text := js_trim(js_str(value))):
      return text
  return None


def _cap(value: str) -> str:
  return value[:1].upper() + value[1:]


def _joined(*parts: str | None) -> str:
  return " ".join(part for part in parts if part)


def file_stem(file_name: str) -> str:
  return _EXTENSION.sub("", file_name, count=1)


def document_title(*, doc_type: str | None, file_name: str, payload: Mapping[str, Any] | None, agreement_title: str | None = None) -> str:
  """The title a document shows: its agreement's, else one made from its type and record, else the file's name."""
  if agreement_title:
    return agreement_title
  p = payload or {}
  fallback = file_stem(file_name)
  match doc_type:
    case "receipt":
      who = _settled(p, "merchant_name")
      return f"Kvitto {who}" if who else fallback
    case "supplier_invoice":
      who = _settled(p, "supplier_name")
      return _joined("Faktura", who, _settled(p, "invoice_number")) if who else fallback
    case "credit_note":
      who = _settled(p, "supplier_name")
      return f"Kreditfaktura {who}" if who else fallback
    case "customer_invoice":
      who = _settled(p, "customer_name")
      return _joined("Kundfaktura", _settled(p, "invoice_number"), who) if who else fallback
    case "bank_statement":
      bank, period = _settled(p, "bank_name"), _settled(p, "period_end")
      return _joined("Kontoutdrag", bank, period) if bank or period else fallback
    case "tax_account_statement":
      return _joined("Skattekontoutdrag", _settled(p, "period_end"))
    case "registration.bolagsverket":
      return _joined("Registreringsbevis", _settled(p, "company_name"))
    case "filing.bolagsverket":
      what = _settled(p, "filing_type")
      if not what:
        return "Anmälan till Bolagsverket"
      short = _cap(js_trim(_CLAUSE_END.split(what, maxsplit=1)[0]))
      return short if _BOLAGSVERKET.search(short) else f"{short} till Bolagsverket"
    case "decision.skatteverket":
      what = _settled(p, "decision_type")
      return f"{_cap(what)} från Skatteverket" if what else "Beslut från Skatteverket"
    case "minutes.board":
      return _joined("Styrelseprotokoll", _settled(p, "meeting_date"))
    case "minutes.agm":
      return _joined("Extra bolagsstämma" if _settled(p, "meeting_kind") == "extra" else "Bolagsstämma", _settled(p, "meeting_date"))
    case "share_subscription_list":
      return _joined("Teckningslista", _settled(p, "decision_date"))
    case "annual_report":
      end = _settled(p, "fiscal_year_end")
      return f"Årsredovisning {js_slice(end, 4)}" if end else "Årsredovisning"
    case _:
      agreement = _AGREEMENT_NOUN.get(doc_type) if doc_type else None
      return _joined(agreement[0], _settled(p, agreement[1])) if agreement else fallback


def _member(value: Any, key: str) -> Any:
  return value.get(key) if isinstance(value, Mapping) else None


def underlag_payload(extracted: Mapping[str, Any] | None, doc_type: str | None) -> dict[str, Any]:
  """The Underlag reader's fields (extracted_data on the row: the inbox reads every company's receipts and supplier invoices)
  in the payload shape the title and the date read, so a shelf company's receipt is "Kvitto Systembolaget, 2 388,80 kr" and
  not "IMG_7483". The counterparty and the date carry over to any type; the amount only to a receipt or an invoice (or a
  document not typed yet): on minutes or a subscription list the reader's "total" is a prominent figure, not what the
  document is worth."""
  money = doc_type is None or doc_type in _MONEY_TYPES
  supplier = _member(_member(extracted, "supplier"), "name")
  invoice = _member(extracted, "invoice")
  total = _member(_member(extracted, "totals"), "total")
  values: dict[str, Any] = {}
  if supplier and (name := js_trim(supplier)):
    values["merchant_name"] = values["supplier_name"] = name
  if money and (number := _member(invoice, "invoiceNumber")):
    values["invoice_number"] = number
  if issued := _member(invoice, "invoiceDate"):
    values["receipt_date"] = values["invoice_date"] = issued
  if money and is_number(total):
    values["total_amount"] = total
  if money and (currency := _member(invoice, "currency")):
    values["currency"] = currency
  return {field: {"value": v, "normalized": v, "page": None, "quote": None, "confidence": 1} for field, v in values.items()}


def document_date(doc_type: str | None, payload: Mapping[str, Any] | None) -> str | None:
  """The date printed on the document: when it was issued, signed, decided or held; None when the record has none."""
  printed = _settled(payload or {}, *_DATE_FIELDS.get(doc_type or "", _OTHER_DATE_FIELDS))
  return printed if printed and _ISO_DATE.search(printed) else None
