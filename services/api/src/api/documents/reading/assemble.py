"""The assemblers of one reading (src/lib/documents/reading/assemble.ts): each turns one stored source into canonical
values (ReadingValues), and the checks that say when a machine value is corroborated. resolve.py decides between them.

  - project_extraction: the inbox extraction shape (InvoiceExtractionResult), which the model writes, a person
    corrects and the Peppol delivery fills;
  - xml_values: the parsed Peppol UBL, through the same mapping the delivery used to fill the inbox item
    (peppol_document_to_extraction), plus what only the UBL carries (BT-3, BT-40, the VAT category codes, the line
    ids);
  - arkiv_agreement: the document's Arkiv record (document_extractions), an independent extraction with a page and a
    verbatim quote per field.

Numbers are kept as the source held them (jsonb gives ints and floats, the Peppol mapping Decimals) and compared and
computed as the TS's doubles. Pure: no session, no I/O.
"""

import math
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any, NotRequired, TypedDict

from api.common.invariants.org_number import org_number_key, same_org_number
from api.common.invariants.vat_number import is_malformed_eu_vat_number
from api.common.js_error import js_str
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.documents.extract.fields import normalize_date
from api.documents.inbox_kind import InboxDocumentKind, is_inbox_document_kind
from api.documents.reading.types import Corroboration, ReadingFieldName, ReadingInvoiceLine, ReadingVatBreakdownEntry
from api.money import equal_ore, round_ore, round_ore_double, sum_ore, to_double
from api.vat import service as vat

# Canonical values one source holds; a field it has no value for is absent.
type ReadingValueMap = dict[ReadingFieldName, Any]


def _is_record(value: object) -> bool:
  return isinstance(value, dict)


def _record_of(value: object) -> dict[str, Any]:
  return value if isinstance(value, dict) else {}


def _str(value: object) -> str | None:
  if not isinstance(value, str):
    return None
  trimmed = js_trim(value)
  return trimmed or None


def _is_number(value: object) -> bool:
  """`typeof value === 'number'`: a bool is not one."""
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def _num(value: object) -> Any:
  return value if _is_number(value) and math.isfinite(to_double(value)) else None  # type: ignore[arg-type]


def _put(out: ReadingValueMap, field: ReadingFieldName, value: Any) -> None:
  if value is not None:
    out[field] = value


_NOT_ALNUM = js_re(r"[^0-9A-Z]")
_SPACES = js_re(r"\s+")
_ANY_SPACE = js_re(r"\s")
_VAT_PREFIX = js_re(r"^([A-Z]{2})[0-9A-Z]{2,}$")


def _alnum(value: object) -> str:
  """Letters and digits only, upper case: how identifiers compare ('556677-8899' is '5566778899')."""
  return _NOT_ALNUM.sub("", js_str(value).upper())


def _letters(value: object) -> str:
  """Letters and digits only, any case: how names compare (`[^\\p{L}\\p{N}]` removed)."""
  return "".join(ch for ch in js_str(value).lower() if unicodedata.category(ch)[0] in "LN")


def _collapse(value: object) -> str:
  return js_trim(_SPACES.sub(" ", js_str(value)))


def country_from_vat_identifier(vat_identifier: str | None) -> str | None:
  """The country a VAT identifier names: an EU VAT number starts with the member state's code, which is the ISO 3166
  code except Greece's EL and Northern Ireland's XI."""
  if is_malformed_eu_vat_number(vat_identifier):
    return None
  if vat_identifier is None:
    return None
  match = _VAT_PREFIX.match(_ANY_SPACE.sub("", vat_identifier).upper())
  if not match:
    return None
  if match.group(1) == "EL":
    return "GR"
  if match.group(1) == "XI":
    return "GB"
  return match.group(1)


def _vat_breakdown_of(raw: object) -> list[ReadingVatBreakdownEntry]:
  if not isinstance(raw, list):
    return []
  out: list[ReadingVatBreakdownEntry] = []
  for entry in raw:
    row = _record_of(entry)
    rate, base, amount = _num(row.get("rate")), _num(row.get("base")), _num(row.get("amount"))
    if rate is None or base is None or amount is None:
      continue
    out.append({"vat_category_rate": rate, "vat_category_taxable_amount": base, "vat_category_tax_amount": amount})
  return out


def _lines_of(raw: object) -> list[ReadingInvoiceLine]:
  if not isinstance(raw, list):
    return []
  out: list[ReadingInvoiceLine] = []
  for entry in raw:
    line = _record_of(entry)
    net = _num(line.get("lineTotal"))
    if net is None:
      continue
    quantity = _num(line.get("quantity"))
    out.append(
      {
        "invoice_line_identifier": None,
        "item_name": _str(line.get("description")) or "",
        "invoiced_quantity": 1 if quantity is None else quantity,
        "item_net_price": _num(line.get("unitPrice")),
        "invoice_line_net_amount": net,
        "invoiced_item_vat_category_code": None,
        "invoiced_item_vat_rate": _num(line.get("vatRate")),
      }
    )
  return out


def prepaid_deduction(totals: object) -> Any:
  """What the extraction's totals deduct from the total as settled before this payment (BT-113: an applied balance, a
  credit, a deposit), signed like the total so that the amount due is total minus it; 0 for none. Read as a
  magnitude, whichever sign it was printed with; one larger than the total is no reading of a deduction and counts as
  none (crm#1518)."""
  record = _record_of(totals)
  total = _num(record.get("total"))
  prepaid = _num(record.get("prepaidAmount"))
  if total is None or prepaid is None or to_double(prepaid) == 0:
    return 0
  magnitude = round_ore(abs(to_double(prepaid)))
  if magnitude > round_ore(abs(to_double(total))):
    return 0
  # copy_negate keeps the sign of a zero magnitude, as JS -magnitude does (unary minus on a Decimal drops it).
  return magnitude.copy_negate() if to_double(total) < 0 else magnitude


def project_extraction(raw: object) -> ReadingValueMap:
  """The canonical values of an inbox extraction (InvoiceExtractionResult, as stored: older readings lack the optional
  fields). The seller country is derived from the VAT identifier, since the extraction reads no country, except a
  Swedish one beside an address abroad, which shows the address's country (a business established abroad can register
  for VAT in Sweden). The amount due is the total less what was settled before this payment (BT-115 = BT-112 -
  BT-113): a receipt paid from an account balance is due nothing, while the total stays what is booked."""
  if not isinstance(raw, dict):
    return {}
  supplier = _record_of(raw.get("supplier"))
  invoice = _record_of(raw.get("invoice"))
  totals = _record_of(raw.get("totals"))
  out: ReadingValueMap = {}
  # A value with an EU prefix that is not that state's VAT number (a VAT-code label such as "SESL000D") is neither the
  # seller's VAT number nor its country (crm#1411).
  read_vat = _str(supplier.get("vatNumber"))
  vat_identifier = read_vat if read_vat and not is_malformed_eu_vat_number(read_vat) else None
  _put(out, "seller_name", _str(supplier.get("name")))
  _put(out, "seller_legal_registration_identifier", _str(supplier.get("orgNumber")))
  _put(out, "seller_vat_identifier", vat_identifier)
  address = _str(supplier.get("address"))
  # swedishVatNumberAbroad answers null without a VAT number or an address: only both reach it.
  abroad = vat.swedish_vat_number_abroad({"vatNumber": vat_identifier, "address": address}) if vat_identifier and address else None
  _put(out, "seller_country_code", abroad or country_from_vat_identifier(vat_identifier))
  if is_inbox_document_kind(raw.get("documentKind")):
    out["document_type"] = raw["documentKind"]
  _put(out, "invoice_number", _str(invoice.get("invoiceNumber")))
  _put(out, "invoice_issue_date", _str(invoice.get("invoiceDate")))
  _put(out, "payment_due_date", _str(invoice.get("dueDate")))
  currency = _str(invoice.get("currency"))
  _put(out, "invoice_currency_code", currency.upper() if currency else None)
  total = _num(totals.get("total"))
  prepaid = prepaid_deduction(totals)
  _put(out, "amount_due_for_payment", total if total is None or to_double(prepaid) == 0 else round_ore(to_double(total) - to_double(prepaid)))
  breakdown = _vat_breakdown_of(raw.get("vatBreakdown"))
  if breakdown:
    out["vat_breakdown"] = breakdown
  _put(out, "remittance_information", _str(invoice.get("paymentReference")))
  _put(out, "payment_account_bankgiro", _str(supplier.get("bankgiro")))
  _put(out, "payment_account_plusgiro", _str(supplier.get("plusgiro")))
  _put(out, "payment_account_iban", _str(supplier.get("iban")))
  _put(out, "payment_service_provider_identifier", _str(supplier.get("bic")))
  _put(out, "preceding_invoice_reference", _str(invoice.get("creditedInvoiceNumber")))
  lines = _lines_of(raw.get("lineItems"))
  if lines:
    out["invoice_lines"] = lines
  return out


# Where each field sits in the inbox extraction shape.
EXTRACTION_PATHS: dict[ReadingFieldName, tuple[str] | tuple[str, str]] = {
  "seller_name": ("supplier", "name"),
  "seller_legal_registration_identifier": ("supplier", "orgNumber"),
  "seller_vat_identifier": ("supplier", "vatNumber"),
  "seller_country_code": ("supplier", "vatNumber"),
  "document_type": ("documentKind",),
  "invoice_type_code": ("documentKind",),
  "invoice_number": ("invoice", "invoiceNumber"),
  "invoice_issue_date": ("invoice", "invoiceDate"),
  "payment_due_date": ("invoice", "dueDate"),
  "invoice_currency_code": ("invoice", "currency"),
  "amount_due_for_payment": ("totals", "total"),
  "vat_breakdown": ("vatBreakdown",),
  "remittance_information": ("invoice", "paymentReference"),
  "payment_account_bankgiro": ("supplier", "bankgiro"),
  "payment_account_plusgiro": ("supplier", "plusgiro"),
  "payment_account_iban": ("supplier", "iban"),
  "payment_service_provider_identifier": ("supplier", "bic"),
  "preceding_invoice_reference": ("invoice", "creditedInvoiceNumber"),
  "invoice_lines": ("lineItems",),
}

# Fields read off another field's path rather than stored at their own.
_DERIVED_FIELDS: frozenset[ReadingFieldName] = frozenset({"seller_country_code", "invoice_type_code"})


def fields_at_paths(paths: Iterable[str]) -> set[ReadingFieldName]:
  """The fields stored at the given extraction paths ('supplier.name'), the derived ones (the country from the VAT
  number, BT-3 beside the kind) left out: what a person's marked correction (personFields) covers."""
  wanted = set(paths)
  return {field for field, path in EXTRACTION_PATHS.items() if field not in _DERIVED_FIELDS and ".".join(path) in wanted}


def holds_key(raw: object, field: ReadingFieldName) -> bool:
  """Whether the stored extraction holds the field's key at all, a null included. A person's correction always writes
  the key (a cleared field is an explicit null); a key that is missing was never written, because the reading
  predates the field (iban, bic and creditedInvoiceNumber arrived later), and is no correction."""
  if not isinstance(raw, dict):
    return False
  path = EXTRACTION_PATHS[field]
  if len(path) == 1:
    return path[0] in raw
  parent = raw.get(path[0])
  return isinstance(parent, dict) and path[1] in parent


def _mapped_subtotal(s: Any) -> bool:
  """Same filter as peppol_document_to_extraction's VAT breakdown, so the codes line up with its rows."""
  return s.percent is not None and s.taxable_amount is not None and s.tax_amount is not None


class XmlValues(TypedDict):
  values: ReadingValueMap
  extraction: dict[str, Any]


def xml_values(document: Any, to_extraction: Callable[[Any], dict[str, Any]]) -> XmlValues:
  """The canonical values of a parsed Peppol document (api.invoices.peppol_inbound_ubl.PeppolInboundDocument), and the
  extraction the delivery made of it (what the inbox item held before any correction)."""
  extraction = to_extraction(document)
  values = project_extraction(extraction)
  _put(values, "invoice_type_code", _str(document.type_code))
  country = _str(document.supplier.country_code)
  if country:
    values["seller_country_code"] = country.upper()
  subtotals = [s for s in document.tax_subtotals if _mapped_subtotal(s)]
  if "vat_breakdown" in values:
    breakdown: list[ReadingVatBreakdownEntry] = []
    for i, entry in enumerate(values["vat_breakdown"]):
      code = _str(subtotals[i].category_id) if i < len(subtotals) else None
      breakdown.append({**entry, "vat_category_code": code} if code else entry)
    values["vat_breakdown"] = breakdown
  if "invoice_lines" in values:
    # peppol_document_to_extraction maps every line in order, so index i is UBL line i.
    lines: list[ReadingInvoiceLine] = []
    for i, line in enumerate(values["invoice_lines"]):
      ubl = document.lines[i] if i < len(document.lines) else None
      lines.append(
        {
          **line,
          "invoice_line_identifier": _str(ubl.id) if ubl is not None else None,
          "invoiced_item_vat_category_code": _str(ubl.vat_category_id) if ubl is not None else None,
        }
      )
    values["invoice_lines"] = lines
  return {"values": values, "extraction": extraction}


def _money_key(value: Any) -> float:
  return round_ore_double(to_double(value))


def _number_key(value: Any) -> Any:
  """A number as JSON.stringify compares it: by its double."""
  return to_double(value) if _is_number(value) else value


def _list_key(field: str, value: object) -> Any:
  """One comparable form of a list value: money to the öre, the breakdown in rate order."""
  if not isinstance(value, list):
    return ""
  if field == "vat_breakdown":
    rows = [(_money_key(e["vat_category_rate"]), _money_key(e["vat_category_taxable_amount"]), _money_key(e["vat_category_tax_amount"])) for e in value]
    rows.sort()
    return rows
  return [
    (
      _collapse(line["item_name"]),
      _number_key(line["invoiced_quantity"]),
      None if line["item_net_price"] is None else _money_key(line["item_net_price"]),
      _money_key(line["invoice_line_net_amount"]),
      _number_key(line["invoiced_item_vat_rate"]),
    )
    for line in value
  ]


_IDENTIFIER_FIELDS: frozenset[ReadingFieldName] = frozenset(
  {
    "seller_legal_registration_identifier",
    "seller_vat_identifier",
    "payment_account_bankgiro",
    "payment_account_plusgiro",
    "payment_account_iban",
    "payment_service_provider_identifier",
    "remittance_information",
  }
)


def same_value(field: ReadingFieldName, a: Any, b: Any) -> bool:
  """Whether two sources hold the same value for a field: identifiers ignoring spaces and hyphens, amounts to the öre,
  lists row by row, text after collapsing whitespace. An absent value equals only an absent one."""
  if a is None or b is None:
    return a is None and b is None
  if field in _IDENTIFIER_FIELDS:
    return _alnum(a) == _alnum(b)
  if field == "amount_due_for_payment":
    return _is_number(a) and _is_number(b) and equal_ore(a, b)
  if field in ("vat_breakdown", "invoice_lines"):
    return _list_key(field, a) == _list_key(field, b)
  if field == "invoice_currency_code":
    return _alnum(a) == _alnum(b)
  return _collapse(a) == _collapse(b)


# ---------------------------------------------------------------------------
# The Arkiv record: a second, independent reading with page and quote
# ---------------------------------------------------------------------------


class ArkivRecord(TypedDict):
  """The document's current document_extractions row: `payload` maps an Arkiv schema field to
  `{value?, normalized?, page?, quote?}` (lib/documents/extract/fields.ts ExtractedField, as read back)."""

  schema_type: str
  payload: dict[str, Any]


# Which Arkiv schema field reads the same business term, per schema (lib/documents/extract/schemas.ts).
_ARKIV_FIELDS: dict[ReadingFieldName, dict[str, str]] = {
  "seller_name": {"receipt": "merchant_name", "supplier_invoice": "supplier_name", "credit_note": "supplier_name", "generic": "counterparty_name"},
  "seller_legal_registration_identifier": {
    "receipt": "merchant_org_number",
    "supplier_invoice": "supplier_org_number",
    "credit_note": "supplier_org_number",
    "generic": "counterparty_org_number",
  },
  "invoice_number": {"receipt": "receipt_number", "supplier_invoice": "invoice_number", "credit_note": "credit_note_number"},
  "invoice_issue_date": {"receipt": "receipt_date", "supplier_invoice": "invoice_date", "credit_note": "credit_date", "generic": "document_date"},
  "payment_due_date": {"supplier_invoice": "due_date"},
  "invoice_currency_code": {"receipt": "currency", "supplier_invoice": "currency", "credit_note": "currency", "generic": "currency"},
  "amount_due_for_payment": {"receipt": "total_amount", "supplier_invoice": "total_amount", "credit_note": "total_amount", "generic": "total_amount"},
  "remittance_information": {"supplier_invoice": "ocr_reference"},
  "payment_account_bankgiro": {"supplier_invoice": "bankgiro"},
  "payment_account_plusgiro": {"supplier_invoice": "plusgiro"},
  "preceding_invoice_reference": {"credit_note": "invoice_reference"},
}


def _arkiv_field_for(field: ReadingFieldName, record: Mapping[str, Any] | None) -> dict[str, Any] | None:
  if not record:
    return None
  name = _ARKIV_FIELDS.get(field, {}).get(record["schema_type"])
  stored = record["payload"].get(name) if name else None
  return stored if isinstance(stored, dict) else None


def _arkiv_says(field: ReadingFieldName, value: Any, stored: dict[str, Any]) -> bool:
  theirs = stored.get("normalized")
  if theirs is None:
    theirs = stored.get("value")
  if theirs is None or value is None:
    return False
  match field:
    case "amount_due_for_payment":
      # A credit note's Arkiv record prints the credited amount positive; the inbox books it below zero.
      return _is_number(value) and _is_number(theirs) and equal_ore(abs(to_double(value)), abs(to_double(theirs)))
    case "seller_legal_registration_identifier":
      return same_org_number(js_str(value), js_str(theirs))
    case "invoice_issue_date" | "payment_due_date":
      mine = normalize_date(js_str(value))
      return mine is not None and mine == normalize_date(js_str(theirs))
    case "seller_name":
      return _letters(value) != "" and _letters(value) == _letters(theirs)
    case _:
      return _alnum(value) != "" and _alnum(value) == _alnum(theirs)


class ArkivAgreement(TypedDict):
  agrees: bool
  page: NotRequired[int]
  quote: NotRequired[str]


def arkiv_agreement(field: ReadingFieldName, value: Any, record: Mapping[str, Any] | None) -> ArkivAgreement:
  """Whether the Arkiv record read the same value, and where it stands: the page and the quote are attached only when
  the record agrees, since a quote of a different value would point at the wrong text."""
  stored = _arkiv_field_for(field, record)
  if not stored or not _arkiv_says(field, value, stored):
    return {"agrees": False}
  out: ArkivAgreement = {"agrees": True}
  page = stored.get("page")
  if _is_number(page) and math.isfinite(to_double(page)) and to_double(page).is_integer() and to_double(page) > 0:
    out["page"] = int(to_double(page))
  quote = _str(stored.get("quote"))
  if quote is not None:
    out["quote"] = quote
  return out


def inbox_kind_of_doc_type(doc_type: str | None) -> InboxDocumentKind | None:
  """The inbox kind an Arkiv document type stands for, when it is one of them."""
  return doc_type if doc_type in ("receipt", "supplier_invoice", "credit_note") else None  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Corroboration of a machine value
# ---------------------------------------------------------------------------


class SupplierCard(TypedDict):
  """The matched supplier's card, as the register holds it."""

  name: str | None
  org_number: str | None
  vat_number: str | None
  bankgiro: str | None
  plusgiro: str | None
  iban: str | None


class CorroborationContext(TypedDict):
  # The resolved value of every field, whatever its source: cross-field checks read these.
  values: ReadingValueMap
  arkiv: ArkivRecord | None
  supplier: SupplierCard | None
  # Öresavrundning read with the amount due, for the VAT breakdown sum.
  rounding_amount: Any
  # What the reading deducted from the total as settled before this payment (prepaid_deduction): the breakdown adds
  # up to the total.
  prepaid_amount: NotRequired[Any]


_REGISTER_COLUMNS: dict[str, str] = {
  "seller_name": "name",
  "seller_legal_registration_identifier": "org_number",
  "seller_vat_identifier": "vat_number",
  "payment_account_bankgiro": "bankgiro",
  "payment_account_plusgiro": "plusgiro",
  "payment_account_iban": "iban",
}


def _register_says(field: ReadingFieldName, value: Any, card: Mapping[str, Any] | None) -> bool:
  if not card or value is None:
    return False
  column = _REGISTER_COLUMNS.get(field)
  held = card.get(column) if column else None
  if not held:
    return False
  if field == "seller_name":
    return _letters(held) != "" and _letters(held) == _letters(value)
  return _alnum(held) != "" and _alnum(held) == _alnum(value)


def _vat_identifier_agrees(values: ReadingValueMap) -> bool:
  """A Swedish VAT number is SE, the ten-digit organisationsnummer and 01."""
  org = org_number_key(values.get("seller_legal_registration_identifier"))
  vat_identifier = values.get("seller_vat_identifier")
  compact = _alnum(vat_identifier) if vat_identifier else None
  return org is not None and compact is not None and compact == f"SE{org}01"


def _breakdown_adds_up(values: ReadingValueMap, rounding_amount: Any, prepaid_amount: Any) -> bool:
  """The breakdown's taxable amounts and VAT, with the öresavrundning and less the prepaid amount, add up to the
  amount due (one öre per row of slack)."""
  total = values.get("amount_due_for_payment")
  rows = values.get("vat_breakdown")
  if total is None or not rows:
    return False
  summed = sum_ore(n for r in rows for n in (r["vat_category_taxable_amount"], r["vat_category_tax_amount"]))
  rounding = 0.0 if rounding_amount is None else to_double(rounding_amount)
  expected = round_ore_double(to_double(summed) + rounding - to_double(prepaid_amount))
  return abs(round_ore_double(to_double(total) - expected)) <= round_ore_double(0.01 * len(rows))


def corroborations_for(field: ReadingFieldName, value: Any, ctx: CorroborationContext) -> list[Corroboration]:
  """What agrees with a machine value of `field`; empty when nothing does (Trolig)."""
  found: list[Corroboration] = []
  if arkiv_agreement(field, value, ctx["arkiv"])["agrees"]:
    found.append("second_reading")
  if _register_says(field, value, ctx["supplier"]):
    found.append("supplier_register")
  if field in ("seller_legal_registration_identifier", "seller_vat_identifier") and _vat_identifier_agrees(ctx["values"]):
    found.append("vat_identifier")
  if field in ("amount_due_for_payment", "vat_breakdown") and _breakdown_adds_up(ctx["values"], ctx["rounding_amount"], ctx.get("prepaid_amount", 0)):
    found.append("vat_breakdown")
  return found
