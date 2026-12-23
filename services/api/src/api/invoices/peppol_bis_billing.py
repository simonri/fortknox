"""src/lib/invoices/peppol-bis-billing.ts (ported early by invoicing.api.01): the Peppol BIS Billing 3 (EN 16931 +
Peppol + Sweden CIUS) preflight and the UBL 2.1 invoice it renders.

The XML must match Accounted byte for byte (PLAN 4.6); tests/parity/invoicing pins it on recorded fixtures. The
amounts are the doubles the TS computed with: rows arrive as PostgREST JSON (pg_row: numerics as floats) and every
sum, roundOre and Math.round runs in float arithmetic (round_ore_double, js_math_round), as the TS did.
"""

import base64
import math
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.cash_accounts.ledger_slots import normalize_iban
from api.common.invariants.iso_date import is_sane_date_string
from api.common.invariants.org_number import is_legal_person_org_number, normalize_org_number
from api.common.xml import escape_xml
from api.companies.entity_type import is_entity_type, legal_form_profile, uses_personnummer_as_org_number
from api.invoices.delivery_address import normalize_delivery_address
from api.invoices.display import JS_WHITESPACE, to_single_line
from api.invoices.invoice_attachment_limits import MAX_PEPPOL_ATTACHMENTS_TOTAL_BYTES, PEPPOL_ATTACHMENT_MIME_TYPE
from api.invoices.line_amounts import compute_line_amounts, compute_line_vat, has_line_discount
from api.invoices.payment_accounts import resolve_invoice_payment_account
from api.invoices.payment_rows import invoice_ocr_reference
from api.invoices.peppol_lines import is_peppol_invoice_line
from api.invoices.rounding import get_display_total
from api.mailer.service import EmailAttachment
from api.money import ORE_TOLERANCE, equal_ore, js_math_round, round_ore_double, to_double
from api.payment_files import service as luhn
from api.supplier_invoices import service as supplier_invoices

PEPPOL_BIS_BILLING_CUSTOMIZATION_ID = "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"
PEPPOL_BIS_BILLING_PROFILE_ID = "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"
# Peppol document type identifier for a BIS Billing 3 UBL 2.1 invoice (SMP capability key).
PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID = (
  "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2::Invoice##urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0::2.1"
)

# The invoice number a draft preview carries (cbc:ID); the OCR is derived from it (000000, Luhn-valid). Zeros so nobody
# mistakes it for a real number.
PEPPOL_PREVIEW_INVOICE_NUMBER = "UTKAST-00000"

# Opens the comment a preview carries before the root element. User text in the XML is escaped, so only the generator
# can write it.
_PEPPOL_PREVIEW_MARKER = "<!-- ACCOUNTED-PEPPOL-PREVIEW"
_PEPPOL_PREVIEW_COMMENT = " ".join(
  [
    f"{_PEPPOL_PREVIEW_MARKER}: Förhandsgranskning av ett utkast.",
    "Det här är ingen faktura och den kan inte skickas via Peppol.",
    "Fakturanummer (cbc:ID) och OCR (cbc:PaymentID) är platshållare tills fakturan slutförs.",
    "Preview of a draft: not an invoice and it cannot be sent over Peppol.",
    "The invoice number (cbc:ID) and OCR (cbc:PaymentID) are placeholders until the invoice is finalized. -->",
  ]
)

_SUPPORTED_VAT_RATES = frozenset({6, 12, 25})
# UN/ECE Rec 20 codes for the units the editors suggest (units.test.ts pins the pairing with UNIT_SUGGESTIONS).
UNIT_CODES: dict[str, str] = {
  "st": "EA",
  "tim": "HUR",
  "dag": "DAY",
  "månad": "MON",
  "km": "KMT",
  "kg": "KGM",
  "m": "MTR",
  "kvm": "MTK",
  "år": "ANN",
  "l": "LTR",
  "m3": "MTQ",
  "vecka": "WEE",
}

_JS_WS_OR_HYPHEN = re.compile(f"[{re.escape(JS_WHITESPACE)}-]")
_JS_WS = re.compile(f"[{re.escape(JS_WHITESPACE)}]+")
_SWEDISH_VAT = re.compile(r"^SE[0-9]{12}$")
_PAYMENT_ID = re.compile(r"^[0-9]{2,25}$")
_NON_DIGIT = re.compile(r"[^0-9]")
_FILENAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_EDGE_HYPHENS = re.compile(r"^-+|-+$")


def is_peppol_preview_xml(xml: str) -> bool:
  """True for XML rendered as a draft preview: the send paths refuse it."""
  return _PEPPOL_PREVIEW_MARKER in xml


def _issue(code: str, field: str, message_sv: str, message_en: str) -> dict[str, str]:
  return {"code": code, "field": field, "messageSv": message_sv, "messageEn": message_en}


def _n(value: Any) -> float:
  """A JSON number (or null, which JS arithmetic reads as 0) as the double the TS held."""
  return 0.0 if value is None else to_double(value)


def _is_finite(value: Any) -> bool:
  """Number.isFinite: only an actual finite number (a numeric column may also arrive as a Decimal)."""
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool) and math.isfinite(value)


def _round(value: float) -> float:
  return round_ore_double(value)


def _equal(left: Any, right: Any) -> bool:
  return equal_ore(_n(left), _n(right))


def format_money(value: float) -> str:
  cents = int(js_math_round(round_ore_double(value) * 100))
  sign = "-" if cents < 0 else ""
  absolute = abs(cents)
  return f"{sign}{absolute // 100}.{absolute % 100:02d}"


def format_decimal(value: Any) -> str:
  precision = 1_000_000
  scaled = int(js_math_round(_n(value) * precision))
  sign = "-" if scaled < 0 else ""
  absolute = abs(scaled)
  whole = absolute // precision
  fraction = f"{absolute % precision:06d}".rstrip("0")
  return f"{sign}{whole}.{fraction}" if fraction else f"{sign}{whole}"


def _trim(value: str) -> str:
  return value.strip(JS_WHITESPACE)


def _has_text(value: Any) -> bool:
  return isinstance(value, str) and len(_trim(value)) > 0


def _normalize_vat_number(value: str | None) -> str | None:
  if value is None:
    return None
  return _JS_WS_OR_HYPHEN.sub("", value).upper() or None


def _is_iso_date(value: Any) -> bool:
  return bool(value) and is_sane_date_string(value)


def _country_is_se(country: str | None) -> bool:
  return country is not None and country.upper() == "SE"


def _prepare_party(role: str, source: Mapping[str, Any], vat_required: bool, issues: list[dict[str, str]]) -> dict[str, Any] | None:
  prefix_sv = "Säljaren" if role == "supplier" else "Köparen"
  prefix_en = "The seller" if role == "supplier" else "The buyer"
  field_prefix = "company" if role == "supplier" else "customer"
  code = role.upper()
  org_number = normalize_org_number(source["orgNumber"])
  name = source["name"]
  address_line1, postal_code, city = source["addressLine1"], source["postalCode"], source["city"]

  if not _has_text(name):
    issues.append(_issue(f"{code}_NAME_REQUIRED", f"{field_prefix}.name", f"{prefix_sv} måste ha ett namn.", f"{prefix_en} must have a name."))
  if not org_number:
    issues.append(
      _issue(
        f"{code}_ORG_NUMBER_INVALID",
        f"{field_prefix}.org_number",
        f"{prefix_sv} måste ha ett giltigt svenskt organisationsnummer.",
        f"{prefix_en} must have a valid Swedish organization number.",
      )
    )
  if org_number and not is_legal_person_org_number(org_number):
    issues.append(
      _issue(
        f"{code}_PARTICIPANT_IDENTIFIER_UNSUPPORTED",
        f"{field_prefix}.org_number",
        f"{prefix_sv} måste använda ett organisationsnummer för 0007. Personnummerbaserade identifierare kräver GLN-stöd.",
        f"{prefix_en} must use an organization number for scheme 0007. Personal-identity-based identifiers require GLN support.",
      )
    )
  if not _has_text(address_line1) or not _has_text(postal_code) or not _has_text(city):
    issues.append(
      _issue(
        f"{code}_ADDRESS_REQUIRED",
        f"{field_prefix}.address",
        f"{prefix_sv} måste ha gatuadress, postnummer och ort.",
        f"{prefix_en} must have a street address, postal code, and city.",
      )
    )
  if not _country_is_se(source["country"]):
    issues.append(
      _issue(
        f"{code}_COUNTRY_UNSUPPORTED",
        f"{field_prefix}.country",
        f"{prefix_sv} måste ha Sverige som land för denna Peppol-export.",
        f"{prefix_en} must be located in Sweden for this Peppol export.",
      )
    )

  if (
    not org_number
    or not is_legal_person_org_number(org_number)
    or not _has_text(name)
    or not _has_text(address_line1)
    or not _has_text(postal_code)
    or not _has_text(city)
    or not _country_is_se(source["country"])
  ):
    return None

  vat_number = _normalize_vat_number(source["vatNumber"])
  if vat_required and not vat_number:
    issues.append(
      _issue(
        f"{code}_VAT_NUMBER_REQUIRED",
        f"{field_prefix}.vat_number",
        f"{prefix_sv} måste ha sitt registrerade momsregistreringsnummer.",
        f"{prefix_en} must provide its registered VAT identifier.",
      )
    )
    return None
  if vat_number and not _SWEDISH_VAT.search(vat_number):
    issues.append(
      _issue(
        f"{code}_VAT_NUMBER_INVALID",
        f"{field_prefix}.vat_number",
        f"{prefix_sv} måste ha ett svenskt momsregistreringsnummer med SE följt av 12 siffror.",
        f"{prefix_en} must have a Swedish VAT identifier with SE followed by 12 digits.",
      )
    )
    return None

  def optional(value: str | None) -> str | None:
    return (_trim(value) if value is not None else None) or None

  return {
    "name": _trim(name),
    "orgNumber": org_number,
    "vatNumber": vat_number,
    "addressLine1": _trim(address_line1),
    "addressLine2": optional(source["addressLine2"]),
    "postalCode": _trim(postal_code),
    "city": _trim(city),
    "email": optional(source["email"]),
    "phone": optional(source["phone"]),
  }


def _party_source(row: Mapping[str, Any], name_key: str) -> dict[str, Any]:
  return {
    "name": row.get(name_key),
    "orgNumber": row.get("org_number"),
    "vatNumber": row.get("vat_number"),
    "addressLine1": row.get("address_line1"),
    "addressLine2": row.get("address_line2"),
    "postalCode": row.get("postal_code"),
    "city": row.get("city"),
    "country": row.get("country"),
    "email": row.get("email"),
    "phone": row.get("phone"),
  }


def _format_megabytes(size: int) -> str:
  return f"{js_math_round(size / (1024 * 1024) * 10) / 10:g}"


def peppol_attachment_issues(attachments: Sequence[tuple[str, str | None, int]]) -> list[dict[str, str]]:
  """What an e-faktura cannot carry: a file that is not a PDF, or more file data than MAX_PEPPOL_ATTACHMENTS_TOTAL_BYTES.
  Each attachment is (filename, content_type, size_bytes); the sizes are the bytes actually read. Called by the send so
  it can refuse before an invoice number is taken."""
  issues: list[dict[str, str]] = []
  for index, (filename, content_type, _size) in enumerate(attachments):
    if content_type != PEPPOL_ATTACHMENT_MIME_TYPE:
      issues.append(
        _issue(
          "PEPPOL_ATTACHMENT_NOT_PDF",
          f"attachments[{index}]",
          f"Via Peppol kan bara PDF-filer bifogas, och {filename} är ingen PDF. Ta bort bilagan eller skicka fakturan med e-post.",
          f"Only PDF files can be attached over Peppol, and {filename} is not a PDF. Remove the attachment or send the invoice by email.",
        )
      )
  total = sum(size for _filename, _content_type, size in attachments)
  if total > MAX_PEPPOL_ATTACHMENTS_TOTAL_BYTES:
    limit = _format_megabytes(MAX_PEPPOL_ATTACHMENTS_TOTAL_BYTES)
    size = _format_megabytes(total)
    issues.append(
      _issue(
        "PEPPOL_ATTACHMENTS_TOO_LARGE",
        "attachments",
        f"Bilagorna är {size} MB och får vara högst {limit} MB tillsammans via Peppol. Ta bort en bilaga, komprimera PDF:en eller skicka fakturan med e-post.",
        f"The attachments are {size} MB and may total at most {limit} MB over Peppol. Remove an attachment, compress the PDF or send the invoice by email.",
      )
    )
  return issues


def attachment_facts(attachments: Sequence[EmailAttachment]) -> list[tuple[str, str | None, int]]:
  """What peppol_attachment_issues judges, of the files as read from the archive."""
  return [(file.filename, file.content_type, len(file.content)) for file in attachments]


def _prepare_invoice(
  invoice: Mapping[str, Any],
  customer: Mapping[str, Any],
  items: list[Mapping[str, Any]],
  company: Mapping[str, Any],
  attachments: Sequence[EmailAttachment],
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
  issues: list[dict[str, str]] = []

  if invoice.get("document_type") != "invoice" or is_credit_note_document(invoice) or invoice.get("is_self_billed"):
    issues.append(
      _issue(
        "DOCUMENT_TYPE_UNSUPPORTED",
        "invoice.document_type",
        "Endast vanliga kundfakturor kan exporteras i detta Peppol-format.",
        "Only standard customer invoices can be exported in this Peppol format.",
      )
    )
  if not _has_text(invoice.get("invoice_number")):
    issues.append(
      _issue(
        "INVOICE_NUMBER_REQUIRED",
        "invoice.invoice_number",
        "Fakturan måste vara slutförd och ha ett fakturanummer före export.",
        "The invoice must be finalized and have an invoice number before export.",
      )
    )
  if invoice.get("status") == "cancelled":
    issues.append(
      _issue(
        "CANCELLED_INVOICE_UNSUPPORTED",
        "invoice.status",
        "En makulerad faktura kan inte exporteras till Peppol.",
        "A cancelled invoice cannot be exported to Peppol.",
      )
    )
  if invoice.get("currency") != "SEK":
    issues.append(
      _issue(
        "CURRENCY_UNSUPPORTED",
        "invoice.currency",
        "Denna Peppol-export stöder endast svenska fakturor i SEK.",
        "This Peppol export supports Swedish invoices in SEK only.",
      )
    )
  if (
    not _is_iso_date(invoice.get("invoice_date"))
    or not _is_iso_date(invoice.get("due_date"))
    or (invoice.get("delivery_date") is not None and not _is_iso_date(invoice.get("delivery_date")))
  ):
    issues.append(
      _issue(
        "DATE_INVALID",
        "invoice.dates",
        "Fakturadatum, förfallodatum och leveransdatum måste vara giltiga datum.",
        "Invoice, due, and delivery dates must be valid dates.",
      )
    )
  # BT-10 BuyerReference carries Er referens and BT-13 OrderReference the fakturamärkning; either one satisfies
  # PEPPOL-EN16931-R003.
  if not _has_text(invoice.get("invoice_marking")) and not _has_text(invoice.get("your_reference")):
    issues.append(
      _issue(
        "BUYER_REFERENCE_REQUIRED",
        "invoice.your_reference",
        "Märkning eller Er referens krävs för Peppol när inköpsordernummer saknas.",
        "A marking or buyer reference is required for Peppol when no purchase order reference is available.",
      )
    )
  if _n(invoice.get("deduction_total")) != 0:
    issues.append(
      _issue(
        "DEDUCTION_UNSUPPORTED",
        "invoice.deduction_total",
        "Skattereduktion (ROT, RUT eller grön teknik) stöds ännu inte av Peppol-exporten.",
        "Tax reductions (ROT, RUT or green technology) are not yet supported by the Peppol export.",
      )
    )
  if not company.get("vat_registered") or invoice.get("vat_treatment") not in ("standard_25", "reduced_12", "reduced_6"):
    issues.append(
      _issue(
        "VAT_TREATMENT_UNSUPPORTED",
        "invoice.vat_treatment",
        "Exporten stöder endast momspliktig svensk försäljning med 6, 12 eller 25 procent moms.",
        "The export supports taxable Swedish sales with 6, 12, or 25 percent VAT only.",
      )
    )
  if customer.get("customer_type") != "swedish_business":
    issues.append(
      _issue(
        "BUYER_TYPE_UNSUPPORTED",
        "customer.customer_type",
        "Kunden måste vara ett svenskt företag eller en svensk organisation.",
        "The customer must be a Swedish business or organization.",
      )
    )
  # A form whose org number is the owner's personnummer would publish it as its Peppol identifier, so it waits for a
  # 0088 GLN. An unrecognised entity_type falls through to prepare_party's personnummer-shape check.
  entity_type = company.get("entity_type")
  if is_entity_type(entity_type) and uses_personnummer_as_org_number(entity_type):
    form = legal_form_profile(entity_type).label
    issues.append(
      _issue(
        "SUPPLIER_ENTITY_TYPE_UNSUPPORTED",
        "company.entity_type",
        f"{form} har ägarens personnummer som organisationsnummer och behöver därför ett separat GLN som Peppol-identifierare. GLN kan inte konfigureras ännu.",
        f"The company's legal form ({form}) uses the owner's personal identity number as its organisation number, so it needs a separate GLN as its Peppol identifier. GLN cannot be configured yet.",  # noqa: E501
      )
    )

  supplier = _prepare_party("supplier", _party_source(company, "company_name"), True, issues)
  buyer = _prepare_party("buyer", _party_source(customer, "name"), False, issues)

  # Same payee the PDF and the email print. Peppol is SEK-only, so resolve for SEK; the first valid of bankgiro,
  # plusgiro and IBAN is paid to.
  payee = resolve_invoice_payment_account(company, "SEK", invoice.get("payment_details"))
  iban = normalize_iban(payee.get("iban") if payee else None)
  bic = (_JS_WS.sub("", payee.get("bic") or "").upper() if payee else "") or None
  invoice_number = invoice.get("invoice_number") or ""
  payment: dict[str, Any] | None = None
  bankgiro = payee.get("bankgiro") if payee else None
  plusgiro = payee.get("plusgiro") if payee else None
  if _has_text(bankgiro) and luhn.validate_bankgiro_number(bankgiro):
    payment = {"accountId": _NON_DIGIT.sub("", bankgiro), "branchId": "SE:BANKGIRO", "paymentId": invoice_ocr_reference(company, invoice_number)}
  elif _has_text(plusgiro) and luhn.validate_plusgiro_number(plusgiro):
    payment = {"accountId": _NON_DIGIT.sub("", plusgiro), "branchId": "SE:PLUSGIRO", "paymentId": invoice_ocr_reference(company, invoice_number)}
  elif iban and supplier_invoices.is_valid_iban(iban):
    # PaymentMeansCode stays 30 (SE-R-012, SEK only); BT-83 keeps the OCR reference (UBL-SR-44).
    payment = {
      "accountId": iban,
      "branchId": bic if bic and supplier_invoices.is_valid_bic(bic) else None,
      "paymentId": invoice_ocr_reference(company, invoice_number),
    }
  else:
    issues.append(
      _issue(
        "PAYMENT_ACCOUNT_REQUIRED",
        "company.bankgiro",
        "Ett giltigt Bankgiro, Plusgiro eller IBAN krävs för svensk Peppol-export.",
        "A valid Bankgiro, Plusgiro or IBAN is required for Swedish Peppol export.",
      )
    )
  if payment and not _PAYMENT_ID.search(payment["paymentId"]):
    issues.append(
      _issue(
        "PAYMENT_REFERENCE_INVALID",
        "invoice.invoice_number",
        "Fakturanumret kan inte omvandlas till en giltig OCR-referens.",
        "The invoice number cannot be converted to a valid OCR payment reference.",
      )
    )
    payment = None

  product_items = sorted((item for item in items if is_peppol_invoice_line(item)), key=lambda item: _n(item.get("sort_order")))
  if not product_items:
    issues.append(
      _issue("INVOICE_LINES_REQUIRED", "invoice.items", "Minst en fakturarad med belopp krävs.", "At least one invoice line with an amount is required.")
    )

  tax_groups: dict[float, float] = {}
  for index, item in enumerate(product_items):
    line_field = f"invoice.items.{index}"
    line_no = index + 1
    quantity, unit_price, line_total = item.get("quantity"), item.get("unit_price"), item.get("line_total")
    # A zero or negative quantity is valid (#3553): EN 16931 limits only the item net price (BR-27, never negative), so
    # a deduction is a negative quantity at a positive price, and a 0 x 0 row carries information.
    if not _has_text(item.get("description")) or not _is_finite(quantity) or not _is_finite(unit_price) or unit_price < 0 or not _is_finite(line_total):
      issues.append(
        _issue(
          "INVOICE_LINE_INVALID",
          line_field,
          f"Fakturarad {line_no} måste ha beskrivning, antal, ett pris som inte är negativt och giltiga belopp.",
          f"Invoice line {line_no} must have a description, a quantity, a price that is not negative, and valid amounts.",
        )
      )
    if not UNIT_CODES.get(item.get("unit")):  # type: ignore[arg-type]
      issues.append(
        _issue(
          "UNIT_UNSUPPORTED",
          f"{line_field}.unit",
          f"Enheten på fakturarad {line_no} stöds inte av Peppol-exporten.",
          f"The unit on invoice line {line_no} is not supported by the Peppol export.",
        )
      )
    vat_rate = item.get("vat_rate")
    if vat_rate not in _SUPPORTED_VAT_RATES or isinstance(vat_rate, bool):
      issues.append(
        _issue(
          "VAT_RATE_UNSUPPORTED",
          f"{line_field}.vat_rate",
          f"Momssatsen på fakturarad {line_no} måste vara 6, 12 eller 25 procent.",
          f"The VAT rate on invoice line {line_no} must be 6, 12, or 25 percent.",
        )
      )
    # Net of any line discount, the same exact öre arithmetic the write path stores and BG-27 renders.
    expected = compute_line_amounts(quantity, unit_price, item.get("discount_percent"))
    if not _equal(line_total, _round(expected.net)):
      issues.append(
        _issue(
          "LINE_TOTAL_MISMATCH",
          f"{line_field}.line_total",
          f"Beloppet på fakturarad {line_no} stämmer inte med antal gånger pris minus rabatt.",
          f"The amount on invoice line {line_no} does not equal quantity times price less discount.",
        )
      )
    discount = item.get("discount_percent")
    if discount is not None and (_n(discount) < 0 or _n(discount) > 100):
      issues.append(
        _issue(
          "LINE_DISCOUNT_INVALID",
          f"{line_field}.discount_percent",
          f"Rabatten på fakturarad {line_no} måste vara mellan 0 och 100 procent.",
          f"The discount on invoice line {line_no} must be between 0 and 100 percent.",
        )
      )
    if not _equal(item.get("vat_amount"), compute_line_vat(_n(line_total), _n(vat_rate))):
      issues.append(
        _issue(
          "LINE_VAT_MISMATCH",
          f"{line_field}.vat_amount",
          f"Momsbeloppet på fakturarad {line_no} stämmer inte.",
          f"The VAT amount on invoice line {line_no} is inconsistent.",
        )
      )
    rate_key = _n(vat_rate)
    tax_groups[rate_key] = _round(tax_groups.get(rate_key, 0.0) + _n(line_total))

  tax_breakdown = [
    {"rate": rate, "taxableAmount": taxable, "taxAmount": compute_line_vat(taxable, rate)} for rate, taxable in sorted(tax_groups.items(), key=lambda kv: kv[0])
  ]
  # Sweden permits rounding VAT per line; EN 16931 does not (BR-CO-17). The difference is carried in BT-114 within the
  # band per-line rounding can provably produce: ORE_TOLERANCE * (lines + categories + 1).
  line_vat_total = 0.0
  for item in product_items:
    line_vat_total += _n(item.get("vat_amount"))
  line_vat_total = _round(line_vat_total)
  category_vat_total = 0.0
  for group in tax_breakdown:
    category_vat_total += group["taxAmount"]
  category_vat_total = _round(category_vat_total)
  vat_delta = _round(line_vat_total - category_vat_total)
  vat_delta_band = to_double(ORE_TOLERANCE) * (len(product_items) + len(tax_breakdown) + 1)
  if abs(vat_delta) > vat_delta_band:
    issues.append(
      _issue(
        "VAT_ROUNDING_MISMATCH",
        "invoice.items",
        "Momsbeloppen på fakturaraderna stämmer inte med momsen per momssats. Justera fakturaraderna.",
        "The VAT amounts on the invoice lines do not reconcile with the VAT per rate category. Adjust the invoice lines.",
      )
    )

  subtotal = 0.0
  for item in product_items:
    subtotal += _n(item.get("line_total"))
  calculated_subtotal = _round(subtotal)
  calculated_total = _round(calculated_subtotal + line_vat_total)
  if (
    not _equal(invoice.get("subtotal"), calculated_subtotal)
    or not _equal(invoice.get("vat_amount"), line_vat_total)
    or not _equal(invoice.get("total"), calculated_total)
  ):
    issues.append(
      _issue(
        "INVOICE_TOTALS_MISMATCH",
        "invoice.total",
        "Fakturans delsumma, moms eller total stämmer inte med fakturaraderna.",
        "The invoice subtotal, VAT, or total does not reconcile with its lines.",
      )
    )

  rounding = get_display_total(invoice, company)
  if to_double(rounding["displayed"]) <= 0:
    issues.append(
      _issue("PAYABLE_AMOUNT_INVALID", "invoice.total", "Beloppet att betala måste vara större än noll.", "The payable amount must be greater than zero.")
    )

  issues.extend(peppol_attachment_issues(attachment_facts(attachments)))

  if issues or supplier is None or buyer is None or payment is None:
    return None, issues
  # BT-112 from the amounts the XML prints (BR-CO-15), BT-114 as the öresavrundning plus the VAT delta, BT-115 their
  # sum (BR-CO-16).
  tax_inclusive = _round(_n(invoice.get("subtotal")) + category_vat_total)
  rounding_amount = _round(to_double(rounding["rounding_delta"]) + vat_delta)
  return {
    "supplier": supplier,
    "buyer": buyer,
    "payment": payment,
    "productItems": product_items,
    "taxBreakdown": tax_breakdown,
    "taxInclusiveAmount": tax_inclusive,
    "payableAmount": _round(tax_inclusive + rounding_amount),
    "roundingAmount": rounding_amount,
  }, []


def _render_address(party: Mapping[str, Any]) -> str:
  lines = [
    f"        <cbc:StreetName>{escape_xml(party['addressLine1'])}</cbc:StreetName>",
    f"        <cbc:AdditionalStreetName>{escape_xml(party['addressLine2'])}</cbc:AdditionalStreetName>" if party["addressLine2"] else None,
    f"        <cbc:CityName>{escape_xml(party['city'])}</cbc:CityName>",
    f"        <cbc:PostalZone>{escape_xml(party['postalCode'])}</cbc:PostalZone>",
    "        <cac:Country>",
    "          <cbc:IdentificationCode>SE</cbc:IdentificationCode>",
    "        </cac:Country>",
  ]
  return "\n".join(line for line in lines if line)


def _render_contact(party: Mapping[str, Any]) -> str | None:
  if not party["email"] and not party["phone"]:
    return None
  lines = [
    "      <cac:Contact>",
    f"        <cbc:Telephone>{escape_xml(party['phone'])}</cbc:Telephone>" if party["phone"] else None,
    f"        <cbc:ElectronicMail>{escape_xml(party['email'])}</cbc:ElectronicMail>" if party["email"] else None,
    "      </cac:Contact>",
  ]
  return "\n".join(line for line in lines if line)


def _render_party(wrapper: str, party: Mapping[str, Any], f_skatt: bool) -> str:
  tax_blocks = [
    "\n".join(
      [
        "      <cac:PartyTaxScheme>",
        f"        <cbc:CompanyID>{party['vatNumber']}</cbc:CompanyID>",
        "        <cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>",
        "      </cac:PartyTaxScheme>",
      ]
    )
    if party["vatNumber"]
    else None,
    "\n".join(
      [
        "      <cac:PartyTaxScheme>",
        "        <cbc:CompanyID>Godkänd för F-skatt</cbc:CompanyID>",
        "        <cac:TaxScheme><cbc:ID>TAX</cbc:ID></cac:TaxScheme>",
        "      </cac:PartyTaxScheme>",
      ]
    )
    if wrapper == "AccountingSupplierParty" and f_skatt
    else None,
  ]
  lines = [
    f"  <cac:{wrapper}>",
    "    <cac:Party>",
    f'      <cbc:EndpointID schemeID="0007">{party["orgNumber"]}</cbc:EndpointID>',
    "      <cac:PartyIdentification>",
    f'        <cbc:ID schemeID="0007">{party["orgNumber"]}</cbc:ID>',
    "      </cac:PartyIdentification>",
    "      <cac:PostalAddress>",
    _render_address(party),
    "      </cac:PostalAddress>",
    *tax_blocks,
    "      <cac:PartyLegalEntity>",
    f"        <cbc:RegistrationName>{escape_xml(party['name'])}</cbc:RegistrationName>",
    f'        <cbc:CompanyID schemeID="0007">{party["orgNumber"]}</cbc:CompanyID>',
    "      </cac:PartyLegalEntity>",
    _render_contact(party),
    "    </cac:Party>",
    f"  </cac:{wrapper}>",
  ]
  return "\n".join(line for line in lines if line)


def _sellers_item_identification(company: Mapping[str, Any], item: Mapping[str, Any]) -> list[str]:
  article_number = item.get("article_number")
  article_number = _trim(article_number) if article_number is not None else ""
  if company.get("invoice_show_article_number") is not True or not article_number:
    return []
  return [
    "      <cac:SellersItemIdentification>",
    f"        <cbc:ID>{escape_xml(article_number)}</cbc:ID>",
    "      </cac:SellersItemIdentification>",
  ]


def _render_attachments(attachments: Sequence[EmailAttachment]) -> list[str]:
  """One cac:AdditionalDocumentReference per file (BG-24): BT-122 the file name, BT-125 the content base64-embedded. No
  DocumentTypeCode: in BIS Billing 3 that code marks an invoiced object (BT-18), not an attachment."""
  lines: list[str] = []
  for file in attachments:
    name = escape_xml(to_single_line(file.filename))
    content = base64.b64encode(file.content).decode("ascii")
    lines += [
      "  <cac:AdditionalDocumentReference>",
      f"    <cbc:ID>{name}</cbc:ID>",
      "    <cac:Attachment>",
      f'      <cbc:EmbeddedDocumentBinaryObject mimeCode="{escape_xml(file.content_type)}" filename="{name}">{content}</cbc:EmbeddedDocumentBinaryObject>',
      "    </cac:Attachment>",
      "  </cac:AdditionalDocumentReference>",
    ]
  return lines


def render_delivery(invoice: Mapping[str, Any], buyer_country: str | None) -> str | None:
  """BG-13 Delivery information: BT-72 the actual delivery date, and the invoice's leveransadress (crm#1547) as BG-15
  (BT-75 to BT-80 under DeliveryLocation) and BT-70 (DeliveryParty). BG-15 requires the country (BR-57): the address's
  own, else the goods' delivery_country, else the buyer's; without any the address is left out and the name still goes.
  None when there is nothing to deliver to or date."""
  address = normalize_delivery_address(invoice.get("delivery_address"))
  delivery_date = invoice.get("delivery_date")
  parts = [f"    <cbc:ActualDeliveryDate>{delivery_date}</cbc:ActualDeliveryDate>"] if delivery_date else []
  if address is not None:
    country = next((c for c in (address["country"], invoice.get("delivery_country"), buyer_country) if c is not None), None)
    has_street = address["address_line1"] or address["address_line2"] or address["city"] or address["postal_code"]
    if has_street and country:
      elements = (
        ("StreetName", address["address_line1"]),
        ("AdditionalStreetName", address["address_line2"]),
        ("CityName", address["city"]),
        ("PostalZone", address["postal_code"]),
      )
      parts += [
        "    <cac:DeliveryLocation>",
        "      <cac:Address>",
        *(f"        <cbc:{tag}>{escape_xml(value)}</cbc:{tag}>" for tag, value in elements if value),
        f"        <cac:Country><cbc:IdentificationCode>{escape_xml(country.upper())}</cbc:IdentificationCode></cac:Country>",
        "      </cac:Address>",
        "    </cac:DeliveryLocation>",
      ]
    if address["name"]:
      parts.append(f"    <cac:DeliveryParty><cac:PartyName><cbc:Name>{escape_xml(address['name'])}</cbc:Name></cac:PartyName></cac:DeliveryParty>")
  if not parts:
    return None
  # The date alone keeps the one-line form it always had.
  if len(parts) == 1 and delivery_date:
    return f"  <cac:Delivery><cbc:ActualDeliveryDate>{delivery_date}</cbc:ActualDeliveryDate></cac:Delivery>"
  return "\n".join(["  <cac:Delivery>", *parts, "  </cac:Delivery>"])


def _render_invoice_xml(
  invoice: Mapping[str, Any],
  customer: Mapping[str, Any],
  company: Mapping[str, Any],
  prepared: Mapping[str, Any],
  attachments: Sequence[EmailAttachment],
  preview: bool,
) -> str:
  tax_total = 0.0
  for group in prepared["taxBreakdown"]:
    tax_total += group["taxAmount"]
  tax_total = _round(tax_total)
  tax_subtotals: list[str] = []
  for group in prepared["taxBreakdown"]:
    tax_subtotals += [
      "    <cac:TaxSubtotal>",
      f'      <cbc:TaxableAmount currencyID="SEK">{format_money(group["taxableAmount"])}</cbc:TaxableAmount>',
      f'      <cbc:TaxAmount currencyID="SEK">{format_money(group["taxAmount"])}</cbc:TaxAmount>',
      "      <cac:TaxCategory>",
      "        <cbc:ID>S</cbc:ID>",
      f"        <cbc:Percent>{format_decimal(group['rate'])}</cbc:Percent>",
      "        <cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>",
      "      </cac:TaxCategory>",
      "    </cac:TaxSubtotal>",
    ]
  invoice_lines: list[str] = []
  for index, item in enumerate(prepared["productItems"]):
    # A line discount as a BG-27 allowance: LineExtensionAmount stays the net line_total.
    amounts = compute_line_amounts(item.get("quantity"), item.get("unit_price"), item.get("discount_percent"))
    allowance = (
      [
        "    <cac:AllowanceCharge>",
        "      <cbc:ChargeIndicator>false</cbc:ChargeIndicator>",
        "      <cbc:AllowanceChargeReasonCode>95</cbc:AllowanceChargeReasonCode>",
        "      <cbc:AllowanceChargeReason>Rabatt</cbc:AllowanceChargeReason>",
        f"      <cbc:MultiplierFactorNumeric>{format_decimal(item.get('discount_percent'))}</cbc:MultiplierFactorNumeric>",
        f'      <cbc:Amount currencyID="SEK">{format_money(amounts.discount)}</cbc:Amount>',
        f'      <cbc:BaseAmount currencyID="SEK">{format_money(amounts.gross)}</cbc:BaseAmount>',
        "    </cac:AllowanceCharge>",
      ]
      if has_line_discount(item.get("discount_percent"))
      else []
    )
    invoice_lines += [
      "  <cac:InvoiceLine>",
      f"    <cbc:ID>{index + 1}</cbc:ID>",
      f'    <cbc:InvoicedQuantity unitCode="{UNIT_CODES[item["unit"]]}">{format_decimal(item.get("quantity"))}</cbc:InvoicedQuantity>',
      f'    <cbc:LineExtensionAmount currencyID="SEK">{format_money(_n(item.get("line_total")))}</cbc:LineExtensionAmount>',
      *allowance,
      "    <cac:Item>",
      f"      <cbc:Name>{escape_xml(to_single_line(item.get('description')))}</cbc:Name>",
      # BT-155 Item Seller's identifier: the article number frozen on the line, when the company prints it (crm#1084).
      # UBL orders it after Name and before ClassifiedTaxCategory.
      *_sellers_item_identification(company, item),
      "      <cac:ClassifiedTaxCategory>",
      "        <cbc:ID>S</cbc:ID>",
      f"        <cbc:Percent>{format_decimal(item.get('vat_rate'))}</cbc:Percent>",
      "        <cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>",
      "      </cac:ClassifiedTaxCategory>",
      "    </cac:Item>",
      "    <cac:Price>",
      f'      <cbc:PriceAmount currencyID="SEK">{format_decimal(item.get("unit_price"))}</cbc:PriceAmount>',
      "    </cac:Price>",
      "  </cac:InvoiceLine>",
    ]

  payment = prepared["payment"]
  marking = invoice.get("invoice_marking")
  reference = invoice.get("your_reference")
  order_reference = _trim(marking) if marking is not None else ""
  # Swedish buyers expect BT-10 even when BT-13 is present, so the marking stands in for a missing Er referens.
  buyer_reference = (_trim(reference) if reference is not None else "") or order_reference
  subtotal = _n(invoice.get("subtotal"))
  lines = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    _PEPPOL_PREVIEW_COMMENT if preview else None,
    '<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"',
    '  xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"',
    '  xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">',
    f"  <cbc:CustomizationID>{PEPPOL_BIS_BILLING_CUSTOMIZATION_ID}</cbc:CustomizationID>",
    f"  <cbc:ProfileID>{PEPPOL_BIS_BILLING_PROFILE_ID}</cbc:ProfileID>",
    f"  <cbc:ID>{escape_xml(invoice.get('invoice_number') or '')}</cbc:ID>",
    f"  <cbc:IssueDate>{invoice['invoice_date']}</cbc:IssueDate>",
    f"  <cbc:DueDate>{invoice['due_date']}</cbc:DueDate>",
    "  <cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>",
    f"  <cbc:Note>{escape_xml(invoice['notes'])}</cbc:Note>" if invoice.get("notes") else None,
    "  <cbc:DocumentCurrencyCode>SEK</cbc:DocumentCurrencyCode>",
    f"  <cbc:BuyerReference>{escape_xml(buyer_reference)}</cbc:BuyerReference>",
    *(["  <cac:OrderReference>", f"    <cbc:ID>{escape_xml(order_reference)}</cbc:ID>", "  </cac:OrderReference>"] if order_reference else []),
    # BG-24 supporting documents: after the order reference and before the seller, the UBL 2.1 Invoice element order.
    *_render_attachments(attachments),
    _render_party("AccountingSupplierParty", prepared["supplier"], bool(company.get("f_skatt"))),
    _render_party("AccountingCustomerParty", prepared["buyer"], False),
    # The buyer is a Swedish party (_prepare_party refuses any other country).
    render_delivery(invoice, customer.get("country")),
    "  <cac:PaymentMeans>",
    "    <cbc:PaymentMeansCode>30</cbc:PaymentMeansCode>",
    f"    <cbc:PaymentID>{payment['paymentId']}</cbc:PaymentID>",
    "    <cac:PayeeFinancialAccount>",
    f"      <cbc:ID>{payment['accountId']}</cbc:ID>",
    *(
      ["      <cac:FinancialInstitutionBranch>", f"        <cbc:ID>{payment['branchId']}</cbc:ID>", "      </cac:FinancialInstitutionBranch>"]
      if payment["branchId"]
      else []
    ),
    "    </cac:PayeeFinancialAccount>",
    "  </cac:PaymentMeans>",
    "  <cac:TaxTotal>",
    f'    <cbc:TaxAmount currencyID="SEK">{format_money(tax_total)}</cbc:TaxAmount>',
    *tax_subtotals,
    "  </cac:TaxTotal>",
    "  <cac:LegalMonetaryTotal>",
    f'    <cbc:LineExtensionAmount currencyID="SEK">{format_money(subtotal)}</cbc:LineExtensionAmount>',
    f'    <cbc:TaxExclusiveAmount currencyID="SEK">{format_money(subtotal)}</cbc:TaxExclusiveAmount>',
    f'    <cbc:TaxInclusiveAmount currencyID="SEK">{format_money(prepared["taxInclusiveAmount"])}</cbc:TaxInclusiveAmount>',
    f'    <cbc:PayableRoundingAmount currencyID="SEK">{format_money(prepared["roundingAmount"])}</cbc:PayableRoundingAmount>'
    if prepared["roundingAmount"] != 0
    else None,
    f'    <cbc:PayableAmount currencyID="SEK">{format_money(prepared["payableAmount"])}</cbc:PayableAmount>',
    "  </cac:LegalMonetaryTotal>",
    *invoice_lines,
    "</Invoice>",
    "",
  ]
  return "\n".join(line for line in lines if line)


def generate_peppol_bis_billing_invoice(
  invoice: Mapping[str, Any],
  customer: Mapping[str, Any],
  items: list[Mapping[str, Any]],
  company: Mapping[str, Any],
  attachments: Sequence[EmailAttachment] = (),
  *,
  preview: bool = False,
) -> dict[str, Any]:
  """{ok: True, xml, filename, sender, recipient} or {ok: False, issues: [{code, field, messageSv, messageEn}]}.

  `attachments` are embedded in this order (BG-24, crm#1545). `preview` renders an invoice that has no number yet for
  review (accounted#44): PEPPOL_PREVIEW_INVOICE_NUMBER stands in, the OCR is derived from it, the XML opens with the
  preview marker, the file is named as a preview and the answer carries `preview: True`. It is a no-op for an invoice
  that already has its number: that XML is the real document. A preview is never staged (peppol_delivery refuses it)."""
  number = invoice.get("invoice_number")
  preview = preview and not _has_text(number)
  rendered = {**invoice, "invoice_number": PEPPOL_PREVIEW_INVOICE_NUMBER} if preview else invoice
  prepared, issues = _prepare_invoice(rendered, customer, items, company, attachments)
  if prepared is None:
    return {"ok": False, "issues": issues}
  invoice_id = str(invoice.get("id"))
  filename_number = _EDGE_HYPHENS.sub("", _FILENAME_UNSAFE.sub("-", number if number is not None else invoice_id)) or invoice_id
  return {
    "ok": True,
    "xml": _render_invoice_xml(rendered, customer, company, prepared, attachments, preview),
    "filename": f"peppol-invoice-preview-{filename_number}.xml" if preview else f"peppol-invoice-{filename_number}.xml",
    "sender": {"scheme": "0007", "identifier": prepared["supplier"]["orgNumber"]},
    "recipient": {"scheme": "0007", "identifier": prepared["buyer"]["orgNumber"]},
    **({"preview": True} if preview else {}),
  }
