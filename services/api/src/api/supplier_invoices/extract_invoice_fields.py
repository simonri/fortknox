"""AI-driven invoice/receipt field extraction (port of src/lib/documents/inbox-extraction/extract-invoice-fields.ts,
purchasing.api.03; emptyResult was ported early by purchasing.api.01, ExtractionSchema and htmlToText by
purchasing.api.02).

The uploaded document goes to the configured AI backend through the job-shaped service in api.ai (Claude on
OpenRouter, or any OpenAI-compatible endpoint on a sovereign self-host), which is asked for a structured
InvoiceExtractionResult JSON. The answer is validated against ExtractionSchema; anything that does not parse falls
back to the empty result so the inbox row still lands and the user can fill the fields in manually.
"""

import hashlib
import math
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from api.ai import get_ai_service, read_ai_config
from api.ai.json import extract_json_object as extract_json_object
from api.ai.types import AiDocumentInput, AiMeter, ExtractFromDocumentRequest, ExtractionOk, ImageDocument, PdfDocument, TextDocument
from api.common.abort import AbortSignal
from api.common.invariants.org_number import org_number_key
from api.common.invariants.vat_number import is_malformed_eu_vat_number
from api.common.js_error import error_message, js_slice
from api.common.js_json import json_parse
from api.common.logger import create_logger
from api.common.zod import ZodIssue, ZodValidationError, compile_js_regex, js_trim, received_type
from api.documents.email_date_context import email_context_instruction, settle_dates_by_email
from api.documents.extraction_failure import classify_extraction_error
from api.documents.html_markup import replace_blocks, replace_up_to_last_closer
from api.documents.own_share import keep_own_share_as_total, own_company_instruction
from api.documents.read.image import HEIC_MIME_TYPES, fit_image_for_model
from api.supplier_invoices.extract_prompt import SYSTEM_PROMPT

log = create_logger("invoice-inbox-extract")


def empty_result() -> dict[str, Any]:
  """extract-invoice-fields.ts emptyResult: the extraction skeleton with every field unread."""
  return {
    "documentKind": None,
    "merchantCategory": None,
    "legibility": None,
    "purchaseTime": None,
    "payment": None,
    "supplier": {
      "name": None,
      "orgNumber": None,
      "vatNumber": None,
      "address": None,
      "bankgiro": None,
      "plusgiro": None,
      "iban": None,
      "bic": None,
    },
    "invoice": {
      "invoiceNumber": None,
      "invoiceDate": None,
      "dueDate": None,
      "paymentReference": None,
      "currency": "SEK",
      "servicePeriodStart": None,
      "servicePeriodEnd": None,
      "creditedInvoiceNumber": None,
    },
    "lineItems": [],
    "totals": {"subtotal": None, "vatAmount": None, "total": None, "roundingAmount": None},
    "vatBreakdown": [],
    "prominentAmounts": [],
    "confidence": 0,
  }


# ── htmlToText (ported early by purchasing.api.02 for the mail-body underlag) ──────────────────────────────────────

MAX_EXTRACTION_TEXT_LENGTH = 50_000

# A comment ends at --> or at --!>, as browsers end it. [\s\S] (any character) stays a literal Python class: js_regex
# refuses \S inside a class, and the union of \s and \S is every character under either engine.
_COMMENTS = re.compile(r"<!--[\s\S]*?--!?>")
_COMMENT_CLOSER = re.compile(r"--!?>")
_BLOCK_ENDS = compile_js_regex(r"</(p|div|tr|li|h[1-6]|table|thead|tbody|section|article|blockquote|pre)\s*>", ignore_case=True)
_BREAKS = compile_js_regex(r"<(br|hr)\b[^>]*/?>", ignore_case=True)
_TAGS = compile_js_regex(r"<[^>]+>")
_NAMED_ENTITIES = tuple(
  (compile_js_regex(entity, ignore_case=True), value) for entity, value in (("&nbsp;", " "), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"))
)
_DECIMAL_ENTITY = compile_js_regex(r"&#(\d+);")
_HEX_ENTITY = compile_js_regex(r"&#x([0-9a-f]+);", ignore_case=True)
_AMP_ENTITY = compile_js_regex("&amp;", ignore_case=True)
_SPACES = compile_js_regex(r"[ \t]+")
_WHITESPACE_RUN = compile_js_regex(r"\s+")
_BLANK_LINES = compile_js_regex(r"\n{3,}")


def _code_point(code: int) -> str:
  return chr(code) if 31 < code <= 0x10FFFF else " "


def _decimal_code_point(digits: str) -> str:
  significant = digits.lstrip("0")
  # More than 7 digits is always past 0x10FFFF; int() would also raise on over 4300 digits where Node's Number() does not.
  return " " if len(significant) > 7 else _code_point(int(significant or "0"))


def html_to_text(html: str, max_length: int = MAX_EXTRACTION_TEXT_LENGTH) -> str:
  """Best-effort HTML to text for mail-body invoices (never rendered, so not a sanitiser): script/style/head blocks
  and comments dropped, block boundaries kept as newlines, the entities that occur in practice decoded, whitespace
  collapsed."""
  # Markup that is never closed is read in time that grows with the body (api.documents.html_markup).
  without_blocks = replace_up_to_last_closer(replace_blocks(html, ("script", "style", "head", "title"), "spaces", " "), _COMMENTS, " ", _COMMENT_CLOSER)
  with_breaks = replace_up_to_last_closer(_BLOCK_ENDS.sub("\n", without_blocks), _BREAKS, "\n", ">")
  stripped = replace_up_to_last_closer(with_breaks, _TAGS, " ", ">")
  decoded = stripped
  for pattern, value in _NAMED_ENTITIES:
    decoded = pattern.sub(value, decoded)
  decoded = _DECIMAL_ENTITY.sub(lambda m: _decimal_code_point(m.group(1)), decoded)
  decoded = _HEX_ENTITY.sub(lambda m: _code_point(int(m.group(1), 16)), decoded)
  decoded = _AMP_ENTITY.sub("&", decoded)
  # A run of whitespace that holds a line break becomes that one break, as \s*\n\s* made it; that pattern searched a
  # long run without a break again from each of its characters.
  joined = _WHITESPACE_RUN.sub(lambda m: "\n" if "\n" in m.group() else m.group(), _SPACES.sub(" ", decoded))
  out = _BLANK_LINES.sub("\n\n", joined)
  return js_slice(js_trim(out), max_length)


# ── ExtractionSchema ─────────────────────────────────────────────────────────────────────────────────────────────────
#
# Zod's z.object() parse written out by hand: .catch(null) on the classification fields (a hallucinated enum degrades
# to unknown) has no pydantic counterpart. Unknown keys are stripped, keys come out in the schema's order, an
# `.optional()` key that is absent stays absent, and every issue is collected before the parse fails.

_DOCUMENT_KINDS = ("receipt", "supplier_invoice", "credit_note", "government_letter", "other")
_PAYMENT_METHODS = ("card", "swish", "cash", "invoice", "other")
_MERCHANT_CATEGORIES = ("restaurant", "cafe", "taxi", "parking", "fuel", "grocery", "hotel", "other")
_LEGIBILITY = ("good", "partial", "unreadable")
_PURCHASE_TIME = compile_js_regex(r"^([01]\d|2[0-3]):[0-5]\d$")
_DIGITS = compile_js_regex(r"^\d+$")
_MISSING = object()
_COST_ACCOUNT_SOURCE = r"^[4-7]\d{3}$"
_COST_ACCOUNT = compile_js_regex(_COST_ACCOUNT_SOURCE)

type _Path = list[str | int]


class _Issues:
  def __init__(self) -> None:
    self.issues: list[ZodIssue] = []

  def type_(self, path: _Path, expected: str, value: Any) -> None:
    received = "undefined" if value is _MISSING else received_type(value)
    self.issues.append(ZodIssue("invalid_type", path, f"Invalid input: expected {expected}, received {received}", {"expected": expected}))

  def bound(self, path: _Path, kind: str, limit: int) -> None:
    small = kind == "too_small"
    message = f"{'Too small' if small else 'Too big'}: expected number to be {'>=' if small else '<='}{limit}"
    self.issues.append(ZodIssue(kind, path, message, {"origin": "number", "minimum" if small else "maximum": limit, "inclusive": True}))


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _string(issues: _Issues, path: _Path, value: Any, *, nullable: bool) -> Any:
  if isinstance(value, str) or (nullable and value is None):
    return value
  issues.type_(path, "string", value)
  return None


def _number(issues: _Issues, path: _Path, value: Any, *, nullable: bool, minimum: int | None = None, maximum: int | None = None) -> Any:
  if nullable and value is None:
    return None
  if not _is_number(value):
    issues.type_(path, "number", value)
    return None
  if minimum is not None and value < minimum:
    issues.bound(path, "too_small", minimum)
  if maximum is not None and value > maximum:
    issues.bound(path, "too_big", maximum)
  return value


def _caught_enum(value: Any, options: tuple[str, ...]) -> Any:
  """z.enum(options).nullable().catch(null)."""
  return value if value is None or value in options else None


def _object(issues: _Issues, path: _Path, value: Any) -> dict[str, Any] | None:
  if isinstance(value, dict):
    return value
  issues.type_(path, "object", value)
  return None


def _array(issues: _Issues, path: _Path, value: Any) -> list[Any] | None:
  if isinstance(value, list):
    return value
  issues.type_(path, "array", value)
  return None


def _payment(value: Any) -> Any:
  """z.object({method, cardLast4}).nullable().catch(null), each field caught on its own."""
  if not isinstance(value, dict):
    return None
  card = value.get("cardLast4")
  card_ok = card if isinstance(card, str) and len(card) == 4 and _DIGITS.match(card) else None
  return {"method": _caught_enum(value.get("method"), _PAYMENT_METHODS), "cardLast4": card_ok}


def _prominent_amounts(value: Any) -> list[Any]:
  """z.array(z.object({amount, label})).catch([])."""
  if not isinstance(value, list):
    return []
  out: list[dict[str, Any]] = []
  for entry in value:
    if not isinstance(entry, dict) or not _is_number(entry.get("amount")):
      return []
    label = entry.get("label", _MISSING)
    if not (label is None or isinstance(label, str)):
      return []
    out.append({"amount": entry["amount"], "label": label})
  return out


def _parse_line_items(issues: _Issues, root: dict[str, Any], out: dict[str, Any], *, agent: bool) -> None:
  line_items = _array(issues, ["lineItems"], _required(root, "lineItems"))
  if line_items is None:
    return
  parsed_lines: list[dict[str, Any]] = []
  for i, entry in enumerate(line_items):
    at: _Path = ["lineItems", i]
    line = _object(issues, at, entry)
    if line is None:
      continue
    parsed_line = {
      "description": _string(issues, [*at, "description"], _required(line, "description"), nullable=False),
      "quantity": _number(issues, [*at, "quantity"], _required(line, "quantity"), nullable=False),
      "unitPrice": _number(issues, [*at, "unitPrice"], _required(line, "unitPrice"), nullable=True),
      "lineTotal": _number(issues, [*at, "lineTotal"], _required(line, "lineTotal"), nullable=False),
      "vatRate": _number(issues, [*at, "vatRate"], _required(line, "vatRate"), nullable=True, minimum=0, maximum=100),
    }
    suggestion = _required(line, "accountSuggestion")
    if agent:
      parsed_line["accountSuggestion"] = _string(issues, [*at, "accountSuggestion"], suggestion, nullable=True)
      if isinstance(suggestion, str) and not _COST_ACCOUNT.search(suggestion):
        issues.issues.append(
          ZodIssue("invalid_format", [*at, "accountSuggestion"], f"Invalid string: must match pattern /{_COST_ACCOUNT_SOURCE}/", {"format": "regex"})
        )
    else:
      if not (suggestion is None or isinstance(suggestion, str)):
        issues.issues.append(ZodIssue("invalid_union", [*at, "accountSuggestion"], "Invalid input"))
      # Forced to null: BAS account assignment is never delegated to an unvalidated AI output.
      parsed_line["accountSuggestion"] = None
    parsed_lines.append(parsed_line)
  out["lineItems"] = parsed_lines


def _required(source: dict[str, Any], key: str) -> Any:
  return source.get(key, _MISSING)


def parse_extraction_schema(raw: Any) -> dict[str, Any]:
  """ExtractionSchema.parse(raw): the parsed reading (without `confidence`), or ZodValidationError."""
  return _parse(raw, agent=False)


def parse_agent_extraction_schema(raw: Any) -> dict[str, Any]:
  """AgentExtractionSchema.parse(raw): an agent-supplied reading. Unlike an AI extractor's, accountSuggestion is
  kept: agents can reliably assign a BAS expense account, and the regex holds it to the class 4-7 cost range."""
  return _parse(raw, agent=True)


def _parse(raw: Any, *, agent: bool) -> dict[str, Any]:
  issues = _Issues()
  root = _object(issues, [], raw)
  if root is None:
    raise ZodValidationError(issues.issues)
  out: dict[str, Any] = {}

  if "documentKind" in root:
    out["documentKind"] = _caught_enum(root["documentKind"], _DOCUMENT_KINDS)
  if "merchantCategory" in root:
    out["merchantCategory"] = _caught_enum(root["merchantCategory"], _MERCHANT_CATEGORIES)
  if "legibility" in root:
    out["legibility"] = _caught_enum(root["legibility"], _LEGIBILITY)
  if "purchaseTime" in root:
    value = root["purchaseTime"]
    out["purchaseTime"] = value if isinstance(value, str) and _PURCHASE_TIME.match(value) else None
  if "payment" in root:
    out["payment"] = _payment(root["payment"])

  supplier = _object(issues, ["supplier"], _required(root, "supplier"))
  if supplier is not None:
    parsed_supplier: dict[str, Any] = {}
    for key in ("name", "orgNumber", "vatNumber", "address", "bankgiro", "plusgiro"):
      parsed_supplier[key] = _string(issues, ["supplier", key], _required(supplier, key), nullable=True)
    for key in ("iban", "bic"):
      if key in supplier:
        parsed_supplier[key] = _string(issues, ["supplier", key], supplier[key], nullable=True)
    out["supplier"] = parsed_supplier

  invoice = _object(issues, ["invoice"], _required(root, "invoice"))
  if invoice is not None:
    parsed_invoice: dict[str, Any] = {}
    for key in ("invoiceNumber", "invoiceDate", "dueDate", "paymentReference"):
      parsed_invoice[key] = _string(issues, ["invoice", key], _required(invoice, key), nullable=True)
    parsed_invoice["currency"] = _string(issues, ["invoice", "currency"], _required(invoice, "currency"), nullable=False)
    for key in ("servicePeriodStart", "servicePeriodEnd"):
      if key in invoice:
        parsed_invoice[key] = _string(issues, ["invoice", key], invoice[key], nullable=True)
    if "creditedInvoiceNumber" in invoice:
      credited = invoice["creditedInvoiceNumber"]
      parsed_invoice["creditedInvoiceNumber"] = credited if isinstance(credited, str) else None
    out["invoice"] = parsed_invoice

  if not agent:
    _parse_line_items(issues, root, out, agent=False)

  totals = _object(issues, ["totals"], _required(root, "totals"))
  if totals is not None:
    parsed_totals: dict[str, Any] = {key: _number(issues, ["totals", key], _required(totals, key), nullable=True) for key in ("subtotal", "vatAmount", "total")}
    # .nullable().catch(null).optional(): prepaidAmount is what was settled before this payment and deducted to reach the
    # amount due (crm#1518), documentTotal the sum for every party on a document with a row per party (crm#1831).
    for key in ("roundingAmount", "prepaidAmount", "documentTotal"):
      if key in totals:
        parsed_totals[key] = totals[key] if _is_number(totals[key]) else None
    out["totals"] = parsed_totals

  breakdown = _array(issues, ["vatBreakdown"], _required(root, "vatBreakdown"))
  if breakdown is not None:
    parsed_breakdown: list[dict[str, Any]] = []
    for i, entry in enumerate(breakdown):
      row = _object(issues, ["vatBreakdown", i], entry)
      if row is None:
        continue
      parsed_breakdown.append(
        {
          "rate": _number(issues, ["vatBreakdown", i, "rate"], _required(row, "rate"), nullable=False, minimum=0, maximum=100),
          "base": _number(issues, ["vatBreakdown", i, "base"], _required(row, "base"), nullable=False),
          "amount": _number(issues, ["vatBreakdown", i, "amount"], _required(row, "amount"), nullable=False),
        }
      )
    out["vatBreakdown"] = parsed_breakdown

  if "prominentAmounts" in root:
    out["prominentAmounts"] = _prominent_amounts(root["prominentAmounts"])
  if "totalSource" in root:
    out["totalSource"] = _caught_enum(root["totalSource"], ("prominent",))
  if agent:
    # AgentExtractionSchema is ExtractionSchema.omit({lineItems}).extend({lineItems}): the key moves to the end.
    _parse_line_items(issues, root, out, agent=True)

  if issues.issues:
    raise ZodValidationError(issues.issues)
  return out


# ── promoteSingleProminentAmount / dropMalformedVatNumber / stripOwnCompanyAsSupplier ───────────────────────────────────────────────────────


def _is_finite_number(value: Any) -> bool:
  if isinstance(value, bool):
    return False
  if isinstance(value, Decimal):
    return value.is_finite()
  return isinstance(value, int | float) and math.isfinite(value)


def promote_single_prominent_amount(data: dict[str, Any]) -> dict[str, Any]:
  """Give a non-invoice document (bankintyg, avtal) one editable amount field: when it shows exactly one distinct
  non-zero amount, that amount becomes totals.total, stamped totalSource 'prominent' so matching keeps treating it as
  fallback-grade evidence and a user edit of the field clears the stamp. Several amounts are left alone: picking one
  would invent a total the document does not have."""
  if data.get("documentKind") not in ("other", "government_letter"):
    return data
  if data["totals"].get("total") is not None:
    return data
  amounts = [a.get("amount") for a in data.get("prominentAmounts") or []]
  distinct = list(dict.fromkeys(a for a in amounts if _is_finite_number(a) and a != 0))
  if len(distinct) != 1:
    return data
  return {**data, "totals": {**data["totals"], "total": distinct[0]}, "totalSource": "prominent"}


_NON_DIGITS = re.compile(r"[^0-9]")


def _digits_of(value: str | None) -> str:
  """Digits only; the comparable core of a VAT number."""
  return _NON_DIGITS.sub("", value or "")


def _to_org10(value: str | None) -> str:
  """The 10-digit key the supplier matcher compares through (org_number_key), or '' when the input is not an org
  number: junk never matches anything."""
  return org_number_key(value) or ""


def _folded_name(value: str | None) -> str | None:
  return None if value is None else js_trim(value).lower()


def drop_malformed_vat_number(data: dict[str, Any]) -> dict[str, Any]:
  """A VAT number the model read that is not one never reaches the reading (crm#1411): a VAT-code label ("SESL000D" on a
  US seller's invoice) came back as supplier.vatNumber, and its SE prefix made the seller Swedish. An EU-prefixed value
  whose national part is not that state's number is cleared."""
  if not is_malformed_eu_vat_number(data["supplier"].get("vatNumber")):
    return data
  return {**data, "supplier": {**data["supplier"], "vatNumber": None}}


def strip_own_company_as_supplier(data: dict[str, Any], own: dict[str, Any] | None = None) -> dict[str, Any]:
  """Never present the receiving company as its own supplier. Bank agreements and bankintyg print the CUSTOMER's
  company in a prominent Kund block while the issuer sits in a logo, and the model sometimes reads that block as the
  supplier. When the extracted supplier's org number, VAT number (SE<orgnr>01) or exact name is the receiving
  company's own, the whole supplier block is nulled. A name coincidence never outvotes a provably different org
  number.

  An invoice or a credit note whose seller is the company itself is its own sales document, issued from another system
  and sent in (crm#1830), never a purchase: the reading then says documentKind 'other' and sellerIsOwnCompany, which the
  inbox shows as the company's own invoice."""
  if own is None:
    return data
  own_org10 = _to_org10(own.get("orgNumber"))
  supplier = data["supplier"]
  extracted_org10 = _to_org10(supplier.get("orgNumber"))
  extracted_vat = _digits_of(supplier.get("vatNumber"))
  org_hit = own_org10 != "" and extracted_org10 != "" and extracted_org10 == own_org10
  vat_hit = own_org10 != "" and extracted_vat == f"{own_org10}01"
  org_proven_different = own_org10 != "" and extracted_org10 != "" and extracted_org10 != own_org10
  own_name = _folded_name(own.get("name")) or ""
  name_hit = not org_proven_different and own_name != "" and _folded_name(supplier.get("name")) == own_name
  if not org_hit and not vat_hit and not name_hit:
    return data
  own_sales_document = data.get("documentKind") in ("supplier_invoice", "credit_note")
  return {
    **data,
    **({"documentKind": "other", "sellerIsOwnCompany": True} if own_sales_document else {}),
    "supplier": {"name": None, "orgNumber": None, "vatNumber": None, "address": None, "bankgiro": None, "plusgiro": None, "iban": None, "bic": None},
  }


# ── extractInvoiceFields ─────────────────────────────────────────────────────────────────────────────────────────

# HEIC/HEIF are not on the list: they are transcoded first when the decoder can, otherwise the extraction is skipped
# and the user edits the fields by hand. text/html (mail-body invoices) goes to the model as plain text.
SUPPORTED_MEDIA_TYPES = frozenset({"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif", "text/html"})

EXTRACTION_INSTRUCTION = "Extract the fields per the schema. JSON only."

EXTRACTION_DEADLINE_MS = 250_000
"""The longest one extraction may take, its truncation retry included: a provider call that never answered held the
upload's deferred reading until the function was killed, and the document was left with no reading at all (2026-10-26).
A legitimate reading stays well inside this."""


def _nullable(kind: str) -> dict[str, Any]:
  return {"type": [kind, "null"]}


# Hand-maintained JSON-schema mirror of ExtractionSchema, used ONLY in strict JSON mode on an OpenAI-compatible
# endpoint (AI_STRICT_JSON). Permissive on purpose (types and nullability only): the schema parse stays the validator.
EXTRACTION_JSON_SCHEMA: dict[str, Any] = {
  "type": "object",
  "additionalProperties": False,
  "properties": {
    "documentKind": _nullable("string"),
    "merchantCategory": _nullable("string"),
    "legibility": _nullable("string"),
    "purchaseTime": _nullable("string"),
    "payment": {
      "type": ["object", "null"],
      "additionalProperties": False,
      "properties": {"method": _nullable("string"), "cardLast4": _nullable("string")},
      "required": ["method", "cardLast4"],
    },
    "supplier": {
      "type": "object",
      "additionalProperties": False,
      "properties": {
        "name": _nullable("string"),
        "orgNumber": _nullable("string"),
        "vatNumber": _nullable("string"),
        "address": _nullable("string"),
        "bankgiro": _nullable("string"),
        "plusgiro": _nullable("string"),
      },
      "required": ["name", "orgNumber", "vatNumber", "address", "bankgiro", "plusgiro"],
    },
    "invoice": {
      "type": "object",
      "additionalProperties": False,
      "properties": {
        "invoiceNumber": _nullable("string"),
        "invoiceDate": _nullable("string"),
        "dueDate": _nullable("string"),
        "paymentReference": _nullable("string"),
        "currency": {"type": "string"},
        "servicePeriodStart": _nullable("string"),
        "servicePeriodEnd": _nullable("string"),
        "creditedInvoiceNumber": _nullable("string"),
      },
      "required": [
        "invoiceNumber",
        "invoiceDate",
        "dueDate",
        "paymentReference",
        "currency",
        "servicePeriodStart",
        "servicePeriodEnd",
        "creditedInvoiceNumber",
      ],
    },
    "lineItems": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
          "description": {"type": "string"},
          "quantity": {"type": "number"},
          "unitPrice": _nullable("number"),
          "lineTotal": {"type": "number"},
          "vatRate": _nullable("number"),
          "accountSuggestion": {"type": "null"},
        },
        "required": ["description", "quantity", "unitPrice", "lineTotal", "vatRate", "accountSuggestion"],
      },
    },
    "totals": {
      "type": "object",
      "additionalProperties": False,
      "properties": {
        "subtotal": _nullable("number"),
        "vatAmount": _nullable("number"),
        "total": _nullable("number"),
        "roundingAmount": _nullable("number"),
        "prepaidAmount": _nullable("number"),
        "documentTotal": _nullable("number"),
      },
      "required": ["subtotal", "vatAmount", "total", "roundingAmount", "prepaidAmount", "documentTotal"],
    },
    "vatBreakdown": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": False,
        "properties": {"rate": {"type": "number"}, "base": {"type": "number"}, "amount": {"type": "number"}},
        "required": ["rate", "base", "amount"],
      },
    },
    "prominentAmounts": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": False,
        "properties": {"amount": {"type": "number"}, "label": _nullable("string")},
        "required": ["amount", "label"],
      },
    },
  },
  "required": [
    "documentKind",
    "merchantCategory",
    "legibility",
    "purchaseTime",
    "payment",
    "supplier",
    "invoice",
    "lineItems",
    "totals",
    "vatBreakdown",
    "prominentAmounts",
  ],
}


@dataclass(frozen=True, slots=True)
class _Input:
  buffer: bytes
  mime_type: str
  file_name: str


async def _fit_image_for_extraction(upload: _Input) -> _Input:
  """Photos go through the shared fitter (api.documents.read.image): HEIC/HEIF transcoded to JPEG, an oversized photo
  turned upright and fitted. A no-op for PDFs, text and normal-sized supported images. What the fitter cannot make
  readable stays as it was: a HEIC then meets the unsupported-type skip."""
  is_supported_image = upload.mime_type.startswith("image/") and upload.mime_type in SUPPORTED_MEDIA_TYPES
  if upload.mime_type not in HEIC_MIME_TYPES and not is_supported_image:
    return upload
  fitted = await fit_image_for_model(upload.buffer, upload.mime_type)
  if fitted is None:
    return upload
  return replace(upload, buffer=fitted.data, mime_type=fitted.media_type)


def _to_document_input(upload: _Input) -> AiDocumentInput:
  """The upload as the service's document input; HTML becomes plain text."""
  if upload.mime_type == "text/html":
    plain = html_to_text(upload.buffer.decode("utf-8", errors="replace"))
    return TextDocument(text=f"The document is an HTML email invoice, converted to plain text:\n\n{plain}")
  if upload.mime_type == "application/pdf":
    return PdfDocument(data=upload.buffer, file_name=upload.file_name)
  return ImageDocument(data=upload.buffer, media_type=upload.mime_type)  # type: ignore[arg-type]


async def extract_invoice_fields(
  *, buffer: bytes, mime_type: str, file_name: str, own_company: dict[str, Any] | None = None, email_context: dict[str, Any] | None = None
) -> dict[str, Any]:
  """The invoice/receipt reading of one file: `{data, rawText, model}`, or `{data, rawText: None, skipped}` when no
  model call was made (unsupported file type, AI not configured, no vision on this backend, PDF rasterizer missing),
  so callers can tell "nothing to read" from "read and found nothing". Never raises on an extraction failure: the
  empty result comes back instead.

  `own_company` is {orgNumber, name, companyId}: the receiving company, whose identity is stripped from the supplier
  block, whose own row is the total on a document for several parties (crm#1831), and to which the model call is
  metered. `email_context` is the mail the document came with, {subject, receivedAt}: it settles numeric dates that read
  both ways (crm#1749). `failure` on the answer says why a call that was made failed (api.documents.extraction_failure):
  `provider_unavailable` for an outage, a throttle, a dropped connection or the reading's deadline, else `error`."""
  upload = await _fit_image_for_extraction(_Input(bytes(buffer), mime_type, file_name))

  if upload.mime_type not in SUPPORTED_MEDIA_TYPES:
    return {"data": empty_result(), "rawText": None, "skipped": "unsupported_media"}

  # Raw file names can be personal data ("faktura_Sven_Andersson.pdf"): the logs carry a short hash.
  file_name_hash = hashlib.sha256(upload.file_name.encode("utf-8")).hexdigest()[:12]
  service = get_ai_service()
  # One deadline for the whole reading: the truncation retry spends what the first call left.
  signal = AbortSignal.timeout(EXTRACTION_DEADLINE_MS)

  raw_text: str | None = None
  model: str | None = None
  try:
    base_max_tokens = read_ai_config().extraction_max_tokens
    # The mail and the receiving company ride in the instruction, after the document: the system prompt stays one
    # byte-stable, cached text for every reading.
    context = " ".join(line for line in (email_context_instruction(email_context), own_company_instruction(own_company)) if line)
    request = ExtractFromDocumentRequest(
      document=_to_document_input(upload),
      meter=AiMeter(feature="inbox_extract", company_id=(own_company or {}).get("companyId")),
      system=SYSTEM_PROMPT,
      instruction=f"{context}\n\n{EXTRACTION_INSTRUCTION}" if context else EXTRACTION_INSTRUCTION,
      json_schema=EXTRACTION_JSON_SCHEMA,
      max_tokens=base_max_tokens,
      signal=signal,
    )
    result = await service.extract_from_document(request)
    if not isinstance(result, ExtractionOk):
      # Not a failure: the deployment cannot read this document at all.
      log.warn("AI extraction skipped", {"file_name_hash": file_name_hash, "reason": result.skipped})
      return {"data": empty_result(), "rawText": None, "skipped": result.skipped}
    if result.truncated:
      # The output hit max_tokens mid-JSON (line-item-heavy documents): one retry at double the cap. A retry that
      # raises must not sink the first answer, whose text may still parse.
      log.warn("ai_extraction_truncated", {"file_name_hash": file_name_hash, "max_tokens": base_max_tokens, "retrying": True})
      try:
        retry = await service.extract_from_document(replace(request, max_tokens=base_max_tokens * 2))
        if isinstance(retry, ExtractionOk):
          result = retry
          if retry.truncated:
            log.warn("ai_extraction_truncated", {"file_name_hash": file_name_hash, "max_tokens": base_max_tokens * 2, "retrying": False})
      except Exception as retry_err:
        log.warn("ai_extraction_retry_failed", {"file_name_hash": file_name_hash, "error": error_message(retry_err)})
    raw_text = result.text
    model = result.model

    log.info(
      "ai_extraction_usage",
      {
        "file_name_hash": file_name_hash,
        "mime_type": upload.mime_type,
        "model": model,
        "input_tokens": result.usage.input_tokens,
        "output_tokens": result.usage.output_tokens,
        "cache_creation_input_tokens": result.usage.cache_creation_input_tokens,
        "cache_read_input_tokens": result.usage.cache_read_input_tokens,
        **({"pages_rasterized": result.pages_rasterized} if result.pages_rasterized else {}),
      },
    )

    validated = parse_extraction_schema(json_parse(extract_json_object(raw_text)))
    invoice, settled = settle_dates_by_email(validated["invoice"], email_context)
    if settled:
      log.info("ai_extraction_dates_settled_by_email", {"file_name_hash": file_name_hash, "fields": settled})
    # accountSuggestion is already null: the schema parse forces it.
    promoted = promote_single_prominent_amount({**validated, "invoice": invoice, "confidence": 1})
    data = drop_malformed_vat_number(strip_own_company_as_supplier(keep_own_share_as_total(promoted), own_company))
    return {"data": data, "rawText": raw_text, "model": model}
  except Exception as err:
    # An answer that came back and did not parse is the document's problem, never the provider's. The deadline counts as
    # the provider being unavailable: a reading that hits it is a provider that stopped answering.
    failure = "error" if raw_text is not None else classify_extraction_error(err, deadline_reached=signal.aborted)
    log.warn(
      "AI extraction failed",
      {
        "file_name_hash": file_name_hash,
        "mimeType": upload.mime_type,
        "error": error_message(err),
        "hasRawText": raw_text is not None,
        "failure": failure,
      },
    )
    return {"data": empty_result(), "rawText": raw_text, "model": model, "failure": failure}
