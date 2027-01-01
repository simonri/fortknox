"""The receipt or invoice text matched to a transaction, as compact text for the account selector (port of
src/lib/agent/categorize/underlag.ts).

Without it the model sees only the bank line; with it, the supplier, the line items and the VAT of the actual receipt. Read from
the receipts and the inbox items matched to the transaction and from its own attached document. Company-scoped and best-effort:
a failing query is skipped, and '' means there is no underlag."""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import js_slice, js_str
from api.common.js_json import js_to_number
from api.common.zod import js_trim
from api.money import round_ore_double
from api.reconciliation import db

_MAX_UNDERLAG_CHARS: Final = 2500
_MAX_LINE_ITEMS: Final = 8


async def gather_underlag(session: AsyncSession, company_id: str, transaction_id: str, document_id: str | None = None) -> str:
  """gatherUnderlag."""
  matched = {"c": company_id, "t": transaction_id}
  receipts = await _read(
    session,
    """
    SELECT merchant_name, receipt_date, total_amount, vat_amount, currency, is_restaurant, is_systembolaget
      FROM receipts WHERE company_id = :c AND matched_transaction_id = :t
    """,
    matched,
  )
  inbox = await _read(session, "SELECT extracted_data FROM invoice_inbox_items WHERE company_id = :c AND matched_transaction_id = :t", matched)
  documents = (
    await _read(session, "SELECT extracted_data FROM document_attachments WHERE id = :d AND company_id = :c", {"d": document_id, "c": company_id})
    if document_id
    else []
  )

  lines = [line for receipt in receipts if (line := _receipt_line(receipt))]
  lines += [_extraction_line(item["extracted_data"], "Faktura/kvitto (inkorg)") for item in inbox if item["extracted_data"] is not None]
  lines += [_extraction_line(doc["extracted_data"], "Bifogat underlag") for doc in documents if doc["extracted_data"] is not None]
  # A surrogate pair cut in half becomes U+FFFD: a lone surrogate cannot be sent to the model.
  cut = js_slice("\n".join(lines), _MAX_UNDERLAG_CHARS).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
  return js_trim(cut)


async def _read(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  return await db.guarded(session, lambda: db.rows(session, sql, params), [])


def _amount(value: Any, currency: Any) -> str | None:
  """fmt: a model-read amount may be a string, and then reads as Number() reads it."""
  if value is None:
    return None
  number = js_to_number(value) if isinstance(value, str) else float(value) if isinstance(value, int | float | Decimal) else math.nan
  shown = js_str(round_ore_double(number)) if math.isfinite(number) else "NaN"
  return f"{shown} {'SEK' if currency is None else currency}"


def _receipt_line(receipt: Mapping[str, Any]) -> str | None:
  total = _amount(receipt["total_amount"], receipt["currency"])
  vat = _amount(receipt["vat_amount"], receipt["currency"])
  parts = [
    receipt["merchant_name"],
    receipt["receipt_date"],
    f"totalt {total}" if total else None,
    f"moms {vat}" if vat else None,
    "restaurang/representation" if receipt["is_restaurant"] else None,
    "Systembolaget" if receipt["is_systembolaget"] else None,
  ]
  kept = [part for part in parts if part]
  return f"Kvitto: {', '.join(kept)}." if kept else None


def _part(extraction: Any, key: str) -> Mapping[str, Any]:
  value = extraction.get(key) if isinstance(extraction, Mapping) else None
  return value if isinstance(value, Mapping) else {}


def _line_items(extraction: Any) -> list[str]:
  items = extraction.get("lineItems") if isinstance(extraction, Mapping) else None
  if not isinstance(items, list):
    return []
  described = [item.get("description") for item in items[:_MAX_LINE_ITEMS] if isinstance(item, Mapping)]
  return [js_trim(text) for text in described if isinstance(text, str) and js_trim(text)]


def _extraction_line(extraction: Any, label: str) -> str:
  """renderExtraction."""
  invoice, totals = _part(extraction, "invoice"), _part(extraction, "totals")
  supplier = _part(extraction, "supplier").get("name")
  total = _amount(totals.get("total"), invoice.get("currency"))
  vat = _amount(totals.get("vatAmount"), invoice.get("currency"))
  parts = [
    f"leverantör {supplier}" if supplier else None,
    invoice.get("invoiceDate"),
    f"totalt {total}" if total else None,
    f"moms {vat}" if vat else None,
  ]
  head = f"{label}: {', '.join(str(part) for part in parts if part) or 'utläst underlag'}."
  items = _line_items(extraction)
  return f"{head} Rader: {'; '.join(f'"{text}"' for text in items)}." if items else head
