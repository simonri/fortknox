"""src/lib/invoices/peppol-inbound-ubl.ts: inbound Peppol BIS Billing 3 documents, read from the UBL-JSON the Access
Point hands us.

Qvalia's JSON is the xml2js rendering of the UBL XML (verified live 2026-08-21): element keys keep their namespace
prefix (`cac:AccountingSupplierParty`, `cbc:ID`), every element is an array, text sits under `_` and attributes under
`$`. The OASIS UBL-JSON form (no prefixes, attributes beside `_`) is read the same way so a later XML->JSON converter
does not need a second reader.

This is a reader, not a validator: the Access Point validated the document against the Peppol rules before accepting
it. Anything the reader cannot make sense of lands in `warnings` instead of raising, because a received e-invoice is
räkenskapsinformation and must reach the inbox even when a field is odd.

Amounts are the double `Number(text)` gave the TS, held as the Decimal of its shortest digits (api.money.from_double).
"""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.invoices.peppol_identifiers import is_peppol_scheme, normalize_peppol_identifier
from api.money import from_double

type UblJsonNode = Mapping[str, Any]
type PeppolInboundDocumentType = Literal["Invoice", "CreditNote"]


@dataclass(frozen=True, slots=True)
class PeppolInboundEndpoint:
  scheme: str
  identifier: str


@dataclass(frozen=True, slots=True)
class PeppolInboundParty:
  name: str | None
  endpoint: PeppolInboundEndpoint | None
  # cac:PartyLegalEntity/cbc:CompanyID as written, e.g. "556732-1707".
  legal_company_id: str | None
  # Ten digits when a Swedish organisation number could be derived, else None.
  org_number: str | None
  vat_number: str | None
  street: str | None
  additional_street: str | None
  city: str | None
  postal_zone: str | None
  country_code: str | None
  email: str | None
  phone: str | None


@dataclass(frozen=True, slots=True)
class PeppolInboundPaymentMeans:
  code: str | None
  # cbc:PaymentID, for Swedish payments the OCR reference.
  payment_id: str | None
  account_id: str | None
  account_name: str | None
  # cac:FinancialInstitutionBranch/cbc:ID, e.g. SE:BANKGIRO, SE:PLUSGIRO, BBAN, or a BIC.
  branch_id: str | None
  bankgiro: str | None
  plusgiro: str | None
  iban: str | None


@dataclass(frozen=True, slots=True)
class PeppolInboundTaxSubtotal:
  taxable_amount: Decimal | None
  tax_amount: Decimal | None
  category_id: str | None
  percent: Decimal | None
  exemption_reason: str | None


@dataclass(frozen=True, slots=True)
class PeppolInboundLine:
  id: str | None
  name: str | None
  description: str | None
  quantity: Decimal | None
  unit_code: str | None
  price_amount: Decimal | None
  line_extension_amount: Decimal | None
  vat_category_id: str | None
  vat_percent: Decimal | None
  sellers_item_id: str | None
  buyer_accounting_cost: str | None


@dataclass(frozen=True, slots=True)
class PeppolInboundAttachment:
  id: str | None
  description: str | None
  filename: str | None
  mime_type: str | None
  # Base64 as embedded in the document; decoded by the caller.
  base64: str | None
  external_uri: str | None


@dataclass(frozen=True, slots=True)
class PeppolInboundTotals:
  line_extension: Decimal | None
  tax_exclusive: Decimal | None
  tax_inclusive: Decimal | None
  allowance_total: Decimal | None
  charge_total: Decimal | None
  prepaid: Decimal | None
  payable_rounding: Decimal | None
  payable: Decimal | None
  tax_amount: Decimal | None


@dataclass(frozen=True, slots=True)
class PeppolInboundDocument:
  document_type: PeppolInboundDocumentType
  customization_id: str | None
  profile_id: str | None
  document_id: str
  issue_date: str | None
  due_date: str | None
  type_code: str | None
  currency: str | None
  buyer_reference: str | None
  order_reference: str | None
  # For credit notes: the invoice(s) being credited (cac:BillingReference).
  billing_references: list[str]
  note: str | None
  payment_terms_note: str | None
  supplier: PeppolInboundParty
  customer: PeppolInboundParty
  payment_means: list[PeppolInboundPaymentMeans]
  totals: PeppolInboundTotals
  tax_subtotals: list[PeppolInboundTaxSubtotal]
  lines: list[PeppolInboundLine]
  attachments: list[PeppolInboundAttachment]
  warnings: list[str] = field(default_factory=list)


def _as_node(value: Any) -> UblJsonNode | None:
  return value if isinstance(value, Mapping) else None


def _js_string(value: bool | int | float | str) -> str:
  """String(value) for a JSON scalar."""
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int | float):
    return js_number(value)
  return value


def _first_defined(node: UblJsonNode, *keys: str) -> Any:
  """`node[a] ?? node[b] ?? ...`: the first key whose value is neither absent nor null."""
  for key in keys:
    value = node.get(key)
    if value is not None:
      return value
  return None


def ubl_children(node: UblJsonNode | None, name: str) -> list[UblJsonNode]:
  """All child elements named `name`, accepting both prefixed and bare keys."""
  if node is None:
    return []
  raw = _first_defined(node, name, f"cac:{name}", f"cbc:{name}", f"ext:{name}")
  if raw is None:
    return []
  items = raw if isinstance(raw, list) else [raw]
  children: list[UblJsonNode] = []
  for item in items:
    if isinstance(item, str | bool | int | float):
      children.append({"_": _js_string(item)})
    elif isinstance(item, Mapping):
      children.append(item)
  return children


def ubl_first(node: UblJsonNode | None, name: str) -> UblJsonNode | None:
  children = ubl_children(node, name)
  return children[0] if children else None


def ubl_node_text(node: UblJsonNode | None) -> str | None:
  """Text content of an element node (`_`), trimmed, empty -> None."""
  if node is None:
    return None
  raw = node.get("_")
  if isinstance(raw, str):
    trimmed = js_trim(raw)
    return trimmed or None
  if isinstance(raw, bool | int | float):
    return _js_string(raw)
  return None


def ubl_text(node: UblJsonNode | None, name: str) -> str | None:
  return ubl_node_text(ubl_first(node, name))


def ubl_attr(node: UblJsonNode | None, attribute: str) -> str | None:
  """Attribute of an element node: xml2js keeps them under `$`, OASIS beside `_`."""
  if node is None:
    return None
  direct = node.get(attribute)
  if isinstance(direct, str) and js_trim(direct):
    return js_trim(direct)
  bag = node.get("$")
  nested = bag.get(attribute) if isinstance(bag, Mapping) else None
  return js_trim(nested) if isinstance(nested, str) and js_trim(nested) else None


_WHITESPACE = js_re(r"\s")
_JS_DECIMAL_LITERAL = re.compile(r"^[+-]?(?:Infinity|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)$")
_JS_NON_DECIMAL = re.compile(r"^0(?:[xX][0-9a-fA-F]+|[oO][0-7]+|[bB][01]+)$")


def _js_number(text: str) -> float:
  """`Number(text)` for a string without whitespace: NaN for anything StringToNumber does not read."""
  if text == "":
    return 0.0
  if _JS_DECIMAL_LITERAL.match(text):
    return float(text.replace("Infinity", "inf"))
  if _JS_NON_DECIMAL.match(text):
    return float(int(text, 0))
  return math.nan


def ubl_number(node: UblJsonNode | None, name: str) -> Decimal | None:
  text = ubl_text(node, name)
  if text is None:
    return None
  normalized = _WHITESPACE.sub("", text).replace(",", ".", 1)
  value = _js_number(normalized)
  return from_double(value) if math.isfinite(value) else None


_NON_DIGIT = js_re(r"\D")


def _digits_only(value: str | None) -> str:
  return _NON_DIGIT.sub("", value or "")


def swedish_org_number_from(*candidates: str | None) -> str | None:
  """Ten-digit Swedish organisation number from an endpoint or legal id, else None."""
  for candidate in candidates:
    digits = _digits_only(candidate)
    if len(digits) == 10:
      return digits
    # Twelve-digit form (16 + orgnr) used by some senders.
    if len(digits) == 12 and digits.startswith("16"):
      return digits[2:]
  return None


def _read_endpoint(party: UblJsonNode | None) -> PeppolInboundEndpoint | None:
  endpoint = ubl_first(party, "EndpointID")
  identifier = ubl_node_text(endpoint)
  scheme = ubl_attr(endpoint, "schemeID")
  # The archive's CHECK constraints accept four-digit ICD schemes only; an endpoint with anything else is treated as
  # absent rather than let one odd sender block the archive.
  if not identifier or not scheme or not is_peppol_scheme(scheme):
    return None
  normalized = normalize_peppol_identifier(js_trim(scheme), identifier)
  return PeppolInboundEndpoint(scheme=js_trim(scheme), identifier=normalized) if normalized else None


def _read_party(root: UblJsonNode | None, container: str, warnings: list[str]) -> PeppolInboundParty:
  party = ubl_first(ubl_first(root, container), "Party")
  if party is None:
    warnings.append(f"{container} missing")
  address = ubl_first(party, "PostalAddress")
  legal = ubl_first(party, "PartyLegalEntity")
  contact = ubl_first(party, "Contact")
  endpoint = _read_endpoint(party)
  legal_company_id = ubl_text(legal, "CompanyID")
  vat_number: str | None = None
  for scheme in ubl_children(party, "PartyTaxScheme"):
    scheme_id = ubl_text(scheme, "CompanyID")
    if ubl_text(ubl_first(scheme, "TaxScheme"), "ID") == "VAT" and scheme_id:
      vat_number = scheme_id
      break
  party_identification = ubl_text(ubl_first(party, "PartyIdentification"), "ID")
  country_code = ubl_text(ubl_first(address, "Country"), "IdentificationCode")
  swedish = (
    not country_code or country_code.upper() == "SE" or (endpoint is not None and endpoint.scheme == "0007") or (vat_number or "").upper().startswith("SE")
  )
  return PeppolInboundParty(
    name=ubl_text(legal, "RegistrationName") or ubl_text(ubl_first(party, "PartyName"), "Name"),
    endpoint=endpoint,
    legal_company_id=legal_company_id,
    org_number=swedish_org_number_from(
      endpoint.identifier if endpoint is not None and endpoint.scheme == "0007" else None,
      legal_company_id,
      party_identification,
    )
    if swedish
    else None,
    vat_number=vat_number,
    street=ubl_text(address, "StreetName"),
    additional_street=ubl_text(address, "AdditionalStreetName"),
    city=ubl_text(address, "CityName"),
    postal_zone=ubl_text(address, "PostalZone"),
    country_code=country_code,
    email=ubl_text(contact, "ElectronicMail"),
    phone=ubl_text(contact, "Telephone"),
  )


_IBAN = re.compile(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$")


def _read_payment_means(root: UblJsonNode | None) -> list[PeppolInboundPaymentMeans]:
  means_list: list[PeppolInboundPaymentMeans] = []
  for means in ubl_children(root, "PaymentMeans"):
    account = ubl_first(means, "PayeeFinancialAccount")
    account_id = ubl_text(account, "ID")
    branch_id = ubl_text(ubl_first(account, "FinancialInstitutionBranch"), "ID")
    branch = (branch_id or "").upper()
    digits = _digits_only(account_id)
    compact = _WHITESPACE.sub("", account_id or "").upper()
    means_list.append(
      PeppolInboundPaymentMeans(
        code=ubl_text(means, "PaymentMeansCode"),
        payment_id=ubl_text(means, "PaymentID"),
        account_id=account_id,
        account_name=ubl_text(account, "Name"),
        branch_id=branch_id,
        bankgiro=digits if branch == "SE:BANKGIRO" and digits else None,
        plusgiro=digits if branch == "SE:PLUSGIRO" and digits else None,
        iban=compact if _IBAN.match(compact) else None,
      )
    )
  return means_list


def _read_lines(root: UblJsonNode | None, line_element: Literal["InvoiceLine", "CreditNoteLine"]) -> list[PeppolInboundLine]:
  quantity_element = "InvoicedQuantity" if line_element == "InvoiceLine" else "CreditedQuantity"
  lines: list[PeppolInboundLine] = []
  for line in ubl_children(root, line_element):
    item = ubl_first(line, "Item")
    tax = ubl_first(item, "ClassifiedTaxCategory")
    quantity = ubl_first(line, quantity_element)
    lines.append(
      PeppolInboundLine(
        id=ubl_text(line, "ID"),
        name=ubl_text(item, "Name"),
        description=ubl_text(item, "Description") or ubl_text(line, "Note"),
        quantity=ubl_number(line, quantity_element),
        unit_code=ubl_attr(quantity, "unitCode"),
        price_amount=ubl_number(ubl_first(line, "Price"), "PriceAmount"),
        line_extension_amount=ubl_number(line, "LineExtensionAmount"),
        vat_category_id=ubl_text(tax, "ID"),
        vat_percent=ubl_number(tax, "Percent"),
        sellers_item_id=ubl_text(ubl_first(item, "SellersItemIdentification"), "ID"),
        buyer_accounting_cost=ubl_text(line, "AccountingCost"),
      )
    )
  return lines


def _read_attachments(root: UblJsonNode | None) -> list[PeppolInboundAttachment]:
  attachments: list[PeppolInboundAttachment] = []
  for reference in ubl_children(root, "AdditionalDocumentReference"):
    attachment = ubl_first(reference, "Attachment")
    embedded = ubl_first(attachment, "EmbeddedDocumentBinaryObject")
    embedded_text = ubl_node_text(embedded)
    read = PeppolInboundAttachment(
      id=ubl_text(reference, "ID"),
      description=ubl_text(reference, "DocumentDescription"),
      filename=ubl_attr(embedded, "filename"),
      mime_type=ubl_attr(embedded, "mimeCode"),
      base64=_WHITESPACE.sub("", embedded_text) if embedded_text is not None else None,
      external_uri=ubl_text(ubl_first(attachment, "ExternalReference"), "URI"),
    )
    if read.base64 or read.external_uri:
      attachments.append(read)
  return attachments


def parse_ubl_json_document(message: Any) -> PeppolInboundDocument | None:
  """Read an inbound UBL-JSON message. Accepts the message envelope Qvalia returns (`{ Invoice: {...}, integrationId
  }`), a bare root, or a CreditNote. None when no UBL root element can be found."""
  envelope = _as_node(message)
  if envelope is None:
    return None

  document_type: PeppolInboundDocumentType | None = None
  root: UblJsonNode | None = None
  for candidate in ("Invoice", "CreditNote"):
    found = ubl_first(envelope, candidate)
    if found is not None:
      document_type = candidate
      root = found
      break
  if root is None or document_type is None:
    # A bare root: decide by the line element present.
    if ubl_children(envelope, "InvoiceLine"):
      document_type, root = "Invoice", envelope
    elif ubl_children(envelope, "CreditNoteLine"):
      document_type, root = "CreditNote", envelope
    else:
      return None

  warnings: list[str] = []
  document_id = ubl_text(root, "ID")
  if not document_id:
    warnings.append("document id missing")

  totals_node = ubl_first(root, "LegalMonetaryTotal")
  tax_total = ubl_first(root, "TaxTotal")
  tax_subtotals = []
  for subtotal in ubl_children(tax_total, "TaxSubtotal"):
    category = ubl_first(subtotal, "TaxCategory")
    tax_subtotals.append(
      PeppolInboundTaxSubtotal(
        taxable_amount=ubl_number(subtotal, "TaxableAmount"),
        tax_amount=ubl_number(subtotal, "TaxAmount"),
        category_id=ubl_text(category, "ID"),
        percent=ubl_number(category, "Percent"),
        exemption_reason=ubl_text(category, "TaxExemptionReason"),
      )
    )

  lines = _read_lines(root, "InvoiceLine" if document_type == "Invoice" else "CreditNoteLine")
  if not lines:
    warnings.append("no lines")

  totals = PeppolInboundTotals(
    line_extension=ubl_number(totals_node, "LineExtensionAmount"),
    tax_exclusive=ubl_number(totals_node, "TaxExclusiveAmount"),
    tax_inclusive=ubl_number(totals_node, "TaxInclusiveAmount"),
    allowance_total=ubl_number(totals_node, "AllowanceTotalAmount"),
    charge_total=ubl_number(totals_node, "ChargeTotalAmount"),
    prepaid=ubl_number(totals_node, "PrepaidAmount"),
    payable_rounding=ubl_number(totals_node, "PayableRoundingAmount"),
    payable=ubl_number(totals_node, "PayableAmount"),
    tax_amount=ubl_number(tax_total, "TaxAmount"),
  )
  if totals.payable is None:
    warnings.append("payable amount missing")

  # Evaluated in the TS's property order, so the party warnings follow the totals' one.
  supplier = _read_party(root, "AccountingSupplierParty", warnings)
  customer = _read_party(root, "AccountingCustomerParty", warnings)
  billing_references = [
    reference_id for reference in ubl_children(root, "BillingReference") if (reference_id := ubl_text(ubl_first(reference, "InvoiceDocumentReference"), "ID"))
  ]
  return PeppolInboundDocument(
    document_type=document_type,
    customization_id=ubl_text(root, "CustomizationID"),
    profile_id=ubl_text(root, "ProfileID"),
    document_id=document_id or "",
    issue_date=ubl_text(root, "IssueDate"),
    due_date=ubl_text(root, "DueDate") or ubl_text(ubl_first(root, "PaymentMeans"), "PaymentDueDate"),
    type_code=ubl_text(root, "InvoiceTypeCode" if document_type == "Invoice" else "CreditNoteTypeCode"),
    currency=ubl_text(root, "DocumentCurrencyCode"),
    buyer_reference=ubl_text(root, "BuyerReference"),
    order_reference=ubl_text(ubl_first(root, "OrderReference"), "ID"),
    billing_references=billing_references,
    note=ubl_text(root, "Note"),
    payment_terms_note=ubl_text(ubl_first(root, "PaymentTerms"), "Note"),
    supplier=supplier,
    customer=customer,
    payment_means=_read_payment_means(root),
    totals=totals,
    tax_subtotals=tax_subtotals,
    lines=lines,
    attachments=_read_attachments(root),
    warnings=warnings,
  )
