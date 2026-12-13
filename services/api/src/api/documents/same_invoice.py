"""Inbox items that read as one supplier invoice (src/lib/inkorg/same-invoice.ts, documents.api.07): the same supplier
and the same invoice number, and no invoice date that says otherwise.

A paper invoice photographed a page at a time arrives as one item per page, each read with the invoice's supplier and
number but the total only on the page that prints it; a supplier's copy or reminder of an invoice already in the inbox
is the same invoice too. It is registered or booked once; the other items are its extra pages or copies.

Read-time only: nothing is merged, moved or deleted. Each item still open in such a group names the others, and the
one of them already registered or booked when there is exactly one. The reading decides, never the declared kind; a
receipt never joins a group here (the pair rule, inkorg_pairs, is for that), nor does a credit note. A group whose read
dates disagree is left alone. Pure: no session, no I/O. The web copy of the SameInvoice shape is
apps/web/src/lib/inkorg/same-invoice.ts.
"""

import datetime as dt
import json
from collections.abc import Iterable, Mapping
from typing import Any, TypedDict

from api.common.invariants.iso_date import is_iso_date_shaped
from api.documents.inbox_item_state import item_stage
from api.documents.inbox_kind import resolve_inbox_kind
from api.documents.inkorg_pairs import normalise_invoice_number, normalise_supplier_name

# The item columns the rule reads (StageFields, id, created_at, extracted_data): a wire row or a table row.
type SameInvoiceItem = Mapping[str, Any]


class SameInvoice(TypedDict):
  """What an open item's row says about the others read as the same invoice."""

  # The other items read as this invoice, oldest first.
  item_ids: list[str]
  # The one of them registered as a supplier invoice or booked, when exactly one is.
  handled_item_id: str | None


def _get(value: object, key: str) -> Any:
  return value.get(key) if isinstance(value, Mapping) else None


def _invoice_key(item: SameInvoiceItem) -> tuple[str, str | None] | None:
  """Supplier and invoice number as one key (with the read date), or None when the item is no supplier invoice or
  lacks either."""
  data = item.get("extracted_data")
  if _get(data, "documentKind") != "supplier_invoice":
    return None
  if resolve_inbox_kind({"kind_hint": None, "extracted_data": data}) != "supplier_invoice":
    return None
  invoice = _get(data, "invoice")
  supplier = normalise_supplier_name(_get(_get(data, "supplier"), "name"))
  number = normalise_invoice_number(_get(invoice, "invoiceNumber"))
  if not supplier or not number:
    return None
  invoice_date = _get(invoice, "invoiceDate")
  raw = invoice_date[:10] if isinstance(invoice_date, str) else ""
  key = json.dumps([supplier, number], ensure_ascii=False, separators=(",", ":"))
  return key, (raw if is_iso_date_shaped(raw) else None)


def _open(item: SameInvoiceItem) -> bool:
  """Still waiting in the inbox: the items a person or an agent is about to act on."""
  if item.get("routed_to_arkiv_at"):
    return False
  return item_stage(dict(item)) != "booked"


def _created_text(value: object) -> str:
  """`String(created_at ?? '')`; a table row's timestamp reads as the wire's ISO text."""
  if value is None:
    return ""
  if isinstance(value, dt.datetime):
    return value.isoformat()
  return str(value)


def same_invoice_items(items: Iterable[SameInvoiceItem]) -> dict[str, SameInvoice]:
  """The same-invoice groups among `items`, by open item id. Items in no group, and items handled already, are
  absent."""
  groups: dict[str, list[tuple[SameInvoiceItem, str | None]]] = {}
  seen: set[str] = set()
  for item in items:
    item_id = str(item["id"])
    if item_id in seen or item.get("routed_to_arkiv_at"):
      continue
    seen.add(item_id)
    read = _invoice_key(item)
    if not read:
      continue
    groups.setdefault(read[0], []).append((item, read[1]))

  out: dict[str, SameInvoice] = {}
  for group in groups.values():
    if len(group) < 2:
      continue
    if len({date for _item, date in group if date}) > 1:
      continue
    ordered = sorted(group, key=lambda g: (_created_text(g[0].get("created_at")), str(g[0]["id"])))
    handled = [g for g in ordered if not _open(g[0])]
    for item, _date in ordered:
      if not _open(item):
        continue
      out[str(item["id"])] = {
        "item_ids": [str(g[0]["id"]) for g in ordered if str(g[0]["id"]) != str(item["id"])],
        "handled_item_id": str(handled[0][0]["id"]) if len(handled) == 1 else None,
      }
  return out
