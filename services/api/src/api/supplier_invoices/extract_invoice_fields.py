"""Port of src/extensions/general/invoice-inbox/lib/extract-invoice-fields.ts (purchasing.api.03): so far only
emptyResult, ported early by purchasing.api.01 for the inbox sweep, and ExtractionSchema, ported early by
purchasing.api.02 for PUT /extensions/ext/invoice-inbox/items/{id}/extracted-data. The extraction itself lands with
purchasing.api.03.
"""

import math
import re
from typing import Any

from api.common.zod import ZodIssue, ZodValidationError, received_type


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

_DROP_BLOCKS = re.compile(r"<(script|style|head|title)\b[^>]*>[\s\S]*?</\1\s*>", re.IGNORECASE)
_COMMENTS = re.compile(r"<!--[\s\S]*?-->")
_BLOCK_ENDS = re.compile(r"</(p|div|tr|li|h[1-6]|table|thead|tbody|section|article|blockquote|pre)\s*>", re.IGNORECASE)
_BREAKS = re.compile(r"<(br|hr)\b[^>]*/?>", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")
_DECIMAL_ENTITY = re.compile(r"&#(\d+);")
_HEX_ENTITY = re.compile(r"&#x([0-9a-f]+);", re.IGNORECASE)


def _code_point(code: int) -> str:
  return chr(code) if 31 < code <= 0x10FFFF else " "


def html_to_text(html: str, max_length: int = MAX_EXTRACTION_TEXT_LENGTH) -> str:
  """Best-effort HTML to text for mail-body invoices (never rendered, so not a sanitiser): script/style/head blocks
  and comments dropped, block boundaries kept as newlines, the entities that occur in practice decoded, whitespace
  collapsed."""
  without_blocks = _COMMENTS.sub(" ", _DROP_BLOCKS.sub(" ", html))
  with_breaks = _BREAKS.sub("\n", _BLOCK_ENDS.sub("\n", without_blocks))
  stripped = _TAGS.sub(" ", with_breaks)
  decoded = stripped
  for pattern, value in (("&nbsp;", " "), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'")):
    decoded = re.sub(pattern, value, decoded, flags=re.IGNORECASE)
  decoded = _DECIMAL_ENTITY.sub(lambda m: _code_point(int(m.group(1))), decoded)
  decoded = _HEX_ENTITY.sub(lambda m: _code_point(int(m.group(1), 16)), decoded)
  decoded = re.sub("&amp;", "&", decoded, flags=re.IGNORECASE)
  out = re.sub(r"[ \t]+", " ", decoded)
  out = re.sub(r"\s*\n\s*", "\n", out)
  out = re.sub(r"\n{3,}", "\n\n", out)
  return out.strip()[:max_length]


# ── ExtractionSchema ─────────────────────────────────────────────────────────────────────────────────────────────────
#
# Zod's z.object() parse written out by hand: .catch(null) on the classification fields (a hallucinated enum degrades
# to unknown) has no pydantic counterpart. Unknown keys are stripped, keys come out in the schema's order, an
# `.optional()` key that is absent stays absent, and every issue is collected before the parse fails.

_DOCUMENT_KINDS = ("receipt", "supplier_invoice", "credit_note", "government_letter", "other")
_PAYMENT_METHODS = ("card", "swish", "cash", "invoice", "other")
_MERCHANT_CATEGORIES = ("restaurant", "cafe", "taxi", "parking", "fuel", "grocery", "hotel", "other")
_LEGIBILITY = ("good", "partial", "unreadable")
_PURCHASE_TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d\Z")
_DIGITS = re.compile(r"^\d+\Z")
_MISSING = object()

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


def _required(source: dict[str, Any], key: str) -> Any:
  return source.get(key, _MISSING)


def parse_extraction_schema(raw: Any) -> dict[str, Any]:
  """ExtractionSchema.parse(raw): the parsed reading (without `confidence`), or ZodValidationError."""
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

  line_items = _array(issues, ["lineItems"], _required(root, "lineItems"))
  if line_items is not None:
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
      if not (suggestion is None or isinstance(suggestion, str)):
        issues.issues.append(ZodIssue("invalid_union", [*at, "accountSuggestion"], "Invalid input"))
      # Forced to null: BAS account assignment is never delegated to an unvalidated AI output.
      parsed_line["accountSuggestion"] = None
      parsed_lines.append(parsed_line)
    out["lineItems"] = parsed_lines

  totals = _object(issues, ["totals"], _required(root, "totals"))
  if totals is not None:
    parsed_totals: dict[str, Any] = {key: _number(issues, ["totals", key], _required(totals, key), nullable=True) for key in ("subtotal", "vatAmount", "total")}
    if "roundingAmount" in totals:
      rounding = totals["roundingAmount"]
      parsed_totals["roundingAmount"] = rounding if _is_number(rounding) else None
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

  if issues.issues:
    raise ZodValidationError(issues.issues)
  return out
