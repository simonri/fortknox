"""An invoice and its receipt from the same arrival are one purchase (src/lib/inkorg/pairs.ts, documents.api.07).

A supplier's mail often carries both: the invoice and the receipt that says it was paid. Each attachment becomes an
inbox item of its own; read here, they are one purchase: the invoice is the underlag, the receipt its proof of payment.

A pair needs all of:
  - one arrival: the two items share a delivery key (the arrival that produced both, arrival_outputs; for items filed
    before arrivals existed, the inbound mail's id, resend_email_id, or the hunted message's id);
  - one invoice and one receipt, both still in the inbox (read, not booked, not registered, not routed to Arkiv). One
    exception: an invoice registered as a supplier invoice that is not paid yet (`awaiting_payment`) is still the
    purchase its receipt belongs to;
  - the same amount: both totals read, equal to the öre, in one currency;
  - the same document: the invoice number, when both carry one, else the same supplier and the same date;
  - no other reading in the arrival that agrees as well: a receipt that fits two invoices, or an invoice that fits two
    receipts, pairs with neither;
  - not matched to two different bank rows.

Read-time only: nothing is merged and both items stay. Pure: no session, no I/O. Rows are dicts (a wire row or a table
row); item ids are compared and keyed as strings. The web copy of the pairing types is apps/web/src/lib/inkorg/pairs.ts.
"""

import math
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, TypedDict

from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.zod import compile_js_regex, js_trim
from api.documents.inbox_item_state import item_stage
from api.documents.inbox_kind import resolve_inbox_kind

# What made the two one purchase.
type PairBasis = Literal["invoice_number", "supplier_amount_date"]

# An invoice and its receipt, both still in the inbox (or the invoice registered and unpaid):
# `{role: 'invoice', receipt_item_id, basis}` or `{role: 'receipt', invoice_item_id, basis}`.
type PurchasePair = dict[str, Any]

# An open half whose other half is booked already (pair_with_booked_halves): `{role: 'booked_companion',
# booked_item_id, booked_kind: 'invoice' | 'receipt', basis}`; the list adds journal_entry_id, voucher and locked.
type BookedCompanion = dict[str, Any]

# The item columns the pairing reads: id, status, source, resend_email_id, channel_context, kind_hint, extracted_data,
# routed_to_arkiv_at and the StageFields, any of them absent.
type PairableItem = Mapping[str, Any]


class PurchaseFacts(TypedDict):
  """What one document says about the purchase, normalised for comparison."""

  kind: Literal["supplier_invoice", "receipt"]
  invoiceNumber: str | None
  supplier: str | None
  total: float
  currency: str
  date: str | None


_WHITESPACE = compile_js_regex(r"\s+")


def _text(value: object) -> str | None:
  return js_trim(value) if isinstance(value, str) and js_trim(value) != "" else None


def _id(item: PairableItem) -> str:
  return str(item["id"])


def _get(value: object, key: str) -> Any:
  return value.get(key) if isinstance(value, Mapping) else None


def normalise_invoice_number(value: object) -> str | None:
  """An invoice number as printed: case, spaces and a leading # do not make it another one."""
  raw = _text(value)
  if not raw:
    return None
  cleaned = _WHITESPACE.sub("", raw.upper())
  cleaned = cleaned.removeprefix("#")
  return None if cleaned == "" else cleaned


def _letters_and_digits_spaced(value: str) -> str:
  """`value.replace(/[^\\p{L}\\p{N}]+/gu, ' ')`."""
  out: list[str] = []
  gap = False
  for ch in value:
    if _is_letter_or_number(ch):
      out.append(ch)
      gap = False
    elif not gap:
      out.append(" ")
      gap = True
  return "".join(out)


def _is_letter_or_number(ch: str) -> bool:
  return unicodedata.category(ch)[0] in "LN"


def normalise_supplier_name(value: object) -> str | None:
  """A supplier name as read: case and punctuation do not make it another one."""
  raw = _text(value)
  if not raw:
    return None
  cleaned = js_trim(_letters_and_digits_spaced(raw.lower()))
  return None if cleaned == "" else cleaned


def _pair_kind(item: PairableItem) -> Literal["supplier_invoice", "receipt"] | None:
  """Which of the two a document is: the reading of the document itself first (a declared kind comes from the mail's
  plus-address tag and so says the same of every attachment). A credit is neither."""
  data = item.get("extracted_data")
  resolved = resolve_inbox_kind({"kind_hint": item.get("kind_hint"), "extracted_data": data})
  if resolved == "credit_note":
    return None
  read = _get(data, "documentKind")
  if read in ("supplier_invoice", "receipt"):
    return read
  return resolved if resolved in ("supplier_invoice", "receipt") else None


def _js_number(value: object) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool)


def purchase_facts(item: PairableItem) -> PurchaseFacts | None:
  """The purchase facts of an invoice or a receipt, or None for any other document or one without a total."""
  data = item.get("extracted_data")
  kind = _pair_kind(item)
  if not kind:
    return None
  total = _get(_get(data, "totals"), "total")
  if not _js_number(total) or not math.isfinite(total) or total <= 0:
    return None
  invoice = _get(data, "invoice")
  date = _text(_get(invoice, "invoiceDate"))
  return {
    "kind": kind,
    "invoiceNumber": normalise_invoice_number(_get(invoice, "invoiceNumber")),
    "supplier": normalise_supplier_name(_get(_get(data, "supplier"), "name")),
    "total": total,
    "currency": (_text(_get(invoice, "currency")) or "SEK").upper(),
    "date": date[:10] if date and is_iso_date_shaped(date[:10]) else None,
  }


def purchase_agreement(invoice: PurchaseFacts, receipt: PurchaseFacts) -> PairBasis | None:
  """Whether an invoice and a receipt read as the same purchase, and on what: the amount always (to the öre, one
  currency), then the invoice number when both carry one, else the supplier and the date. None when they do not.
  The totals are the reading's JSON numbers, compared as the TS compared its doubles."""
  if invoice["kind"] != "supplier_invoice" or receipt["kind"] != "receipt":
    return None
  if invoice["currency"] != receipt["currency"]:
    return None
  if abs(invoice["total"] - receipt["total"]) >= 0.005:
    return None
  if invoice["invoiceNumber"] and receipt["invoiceNumber"]:
    return "invoice_number" if invoice["invoiceNumber"] == receipt["invoiceNumber"] else None
  if invoice["supplier"] and invoice["supplier"] == receipt["supplier"] and invoice["date"] and invoice["date"] == receipt["date"]:
    return "supplier_amount_date"
  return None


def delivery_keys(item: PairableItem, arrival_ids: Iterable[Any] = ()) -> list[str]:
  """The keys that name the delivery an item came in: every arrival that produced it, the inbound mail it was an
  attachment of, the hunted message it was found in. Two items with a key in common came together."""
  keys = [f"arrival:{a}" for a in arrival_ids]
  mail_id = _text(item.get("resend_email_id"))
  if mail_id:
    keys.append(f"email:{mail_id}")
  message_id = _text(_get(item.get("channel_context"), "mail_message_id"))
  if message_id:
    keys.append(f"message:{message_id}")
  return keys


def _open_for_pairing(item: PairableItem) -> bool:
  """Still waiting in the inbox with its reading landed: the only items a pair is made of."""
  if item.get("routed_to_arkiv_at"):
    return False
  if item.get("status") != "received":
    return False
  return item_stage(dict(item)) in ("needs_action", "linked")


_NONE: frozenset[str] = frozenset()


def _awaiting_payment_invoice(item: PairableItem, awaiting_payment: Iterable[str]) -> bool:
  """An invoice registered as a supplier invoice that is still unpaid: it pairs as an invoice, never as a receipt, and
  only while nothing booked it on a verifikat."""
  return (
    _id(item) in awaiting_payment
    and bool(item.get("created_supplier_invoice_id"))
    and not item.get("created_journal_entry_id")
    and not item.get("routed_to_arkiv_at")
    and _pair_kind(item) == "supplier_invoice"
  )


def _ids(values: Iterable[Any] | None) -> frozenset[str]:
  return frozenset(str(v) for v in values) if values else _NONE


def _arrival_map(value: Mapping[Any, Sequence[Any]] | None) -> dict[str, list[str]]:
  return {str(k): [str(a) for a in v] for k, v in (value or {}).items()}


def _delivery_groups(items: Sequence[PairableItem], arrival_ids: Mapping[str, Sequence[str]]) -> list[list[PairableItem]]:
  """Items grouped by delivery: two items sharing any key are in one group."""
  parent: dict[str, str] = {}

  def find(item_id: str) -> str:
    root = item_id
    while parent.get(root) != root:
      root = parent[root]
    parent[item_id] = root
    return root

  owner_of_key: dict[str, str] = {}
  for item in items:
    item_id = _id(item)
    if item_id not in parent:
      parent[item_id] = item_id
    for key in delivery_keys(item, arrival_ids.get(item_id, [])):
      owner = owner_of_key.get(key)
      if owner is None:
        owner_of_key[key] = item_id
      else:
        parent[find(item_id)] = find(owner)
  groups: dict[str, list[PairableItem]] = {}
  for item in items:
    groups.setdefault(find(_id(item)), []).append(item)
  return [group for group in groups.values() if len(group) > 1]


def _unique(items: Iterable[PairableItem]) -> list[PairableItem]:
  seen: set[str] = set()
  out: list[PairableItem] = []
  for item in items:
    if _id(item) in seen:
      continue
    seen.add(_id(item))
    out.append(item)
  return out


def _with_facts(items: Iterable[PairableItem]) -> list[tuple[PairableItem, PurchaseFacts]]:
  out: list[tuple[PairableItem, PurchaseFacts]] = []
  for item in items:
    facts = purchase_facts(item)
    if facts:
      out.append((item, facts))
  return out


def pair_inbox_items(items: Sequence[PairableItem], options: Mapping[str, Any] | None = None) -> dict[str, PurchasePair]:
  """The invoice and receipt pairs among `items`, by item id: each invoice names its receipt and each receipt its
  invoice. Items in no pair are absent. Options (PairOptions): `arrival_ids` (the arrivals behind each item, by item
  id), `assume_open` (items to read as still open whatever they say now), `awaiting_payment` (invoices registered as a
  supplier invoice that can still take a payment)."""
  options = options or {}
  out: dict[str, PurchasePair] = {}
  assume_open = _ids(options.get("assume_open"))
  awaiting_payment = _ids(options.get("awaiting_payment"))

  for group in _delivery_groups(_unique(items), _arrival_map(options.get("arrival_ids"))):
    open_ = [item for item in group if _id(item) in assume_open or _open_for_pairing(item) or _awaiting_payment_invoice(item, awaiting_payment)]
    read = _with_facts(open_)
    invoices = [r for r in read if r[1]["kind"] == "supplier_invoice"]
    receipts = [r for r in read if r[1]["kind"] == "receipt"]
    if not invoices or not receipts:
      continue

    agreements: list[tuple[PairableItem, PairableItem, PairBasis]] = []
    for invoice, invoice_facts in invoices:
      for receipt, receipt_facts in receipts:
        basis = purchase_agreement(invoice_facts, receipt_facts)
        if not basis:
          continue
        a = invoice.get("matched_transaction_id") or None
        b = receipt.get("matched_transaction_id") or None
        if a and b and str(a) != str(b):
          continue
        agreements.append((invoice, receipt, basis))
    for invoice, receipt, basis in agreements:
      same_invoice = sum(1 for a in agreements if _id(a[0]) == _id(invoice))
      same_receipt = sum(1 for a in agreements if _id(a[1]) == _id(receipt))
      if same_invoice != 1 or same_receipt != 1:
        continue
      out[_id(invoice)] = {"role": "invoice", "receipt_item_id": _id(receipt), "basis": basis}
      out[_id(receipt)] = {"role": "receipt", "invoice_item_id": _id(invoice), "basis": basis}
  return out


def may_pair(item: PairableItem, awaiting_payment: Iterable[Any] = ()) -> bool:
  """The items a pairing has to look at: an invoice or a receipt still open, or an invoice registered and still
  unpaid, the only ones a pair is made of."""
  awaiting = _ids(awaiting_payment)
  return (_open_for_pairing(item) or _awaiting_payment_invoice(item, awaiting)) and purchase_facts(item) is not None


def _booked_half(item: PairableItem, paid_supplier_invoices: frozenset[str]) -> bool:
  """Booked: on a verifikat (its own, or its matched bank row's with this underlag on it), or registered as a
  supplier invoice that is paid. Not routed to Arkiv."""
  if item.get("routed_to_arkiv_at"):
    return False
  if item.get("created_journal_entry_id"):
    return True
  if item.get("created_supplier_invoice_id"):
    return _id(item) in paid_supplier_invoices
  return item_stage(dict(item)) == "booked"


def _agreement_of(a: tuple[PairableItem, PurchaseFacts], b: tuple[PairableItem, PurchaseFacts]) -> PairBasis | None:
  """The invoice and receipt of the two, and on what they agree; None when they do not."""
  if a[1]["kind"] == b[1]["kind"]:
    return None
  invoice, receipt = (a, b) if a[1]["kind"] == "supplier_invoice" else (b, a)
  basis = purchase_agreement(invoice[1], receipt[1])
  if not basis:
    return None
  x = a[0].get("matched_transaction_id") or None
  y = b[0].get("matched_transaction_id") or None
  return None if x and y and str(x) != str(y) else basis


def pair_with_booked_halves(items: Sequence[PairableItem], options: Mapping[str, Any] | None = None) -> dict[str, BookedCompanion]:
  """An open half whose other half was booked already, by the same rule as a pair of two open halves: it is the same
  purchase, so it is never booked or paid again; it belongs on the other half's verifikat as one more underlag.

  One to one, conservatively: the open half agrees with exactly one other document of the arrival (open or booked),
  that one booked, and the booked half agrees with exactly one document of the other kind, this one. Open halves
  already in a pair of two open ones are left to that pair. By open item id. Options (BookedHalfOptions):
  `arrival_ids`, `paired`, `paid_supplier_invoices`."""
  options = options or {}
  out: dict[str, BookedCompanion] = {}
  paired = _ids(options.get("paired"))
  paid = _ids(options.get("paid_supplier_invoices"))

  for group in _delivery_groups(_unique(items), _arrival_map(options.get("arrival_ids"))):
    open_ = _with_facts(item for item in group if _open_for_pairing(item) and _id(item) not in paired)
    booked = _with_facts(item for item in group if _booked_half(item, paid))
    if not open_ or not booked:
      continue
    everyone = [*open_, *booked]

    def agreements_with(one: tuple[PairableItem, PurchaseFacts], everyone: list[tuple[PairableItem, PurchaseFacts]] = everyone) -> list[Any]:
      found: list[tuple[tuple[PairableItem, PurchaseFacts], PairBasis]] = []
      for other in everyone:
        if _id(other[0]) == _id(one[0]):
          continue
        basis = _agreement_of(one, other)
        if basis:
          found.append((other, basis))
      return found

    for half in open_:
      agreements = agreements_with(half)
      if len(agreements) != 1:
        continue
      other, basis = agreements[0]
      if not any(other is b for b in booked):
        continue
      if len(agreements_with(other)) != 1:
        continue
      # An open half matched to a bank row of its own waits on that row, not on the other half's booking.
      own_row = half[0].get("matched_transaction_id")
      other_row = other[0].get("matched_transaction_id")
      if own_row and (other_row is None or str(own_row) != str(other_row)):
        continue
      out[_id(half[0])] = {
        "role": "booked_companion",
        "booked_item_id": _id(other[0]),
        "booked_kind": "invoice" if other[1]["kind"] == "supplier_invoice" else "receipt",
        "basis": basis,
      }
  return out


def may_be_booked_half(item: PairableItem, paid_supplier_invoices: Iterable[Any] = ()) -> bool:
  """An open item whose other half is booked already (pair_with_booked_halves): it rides on that booking."""
  return _booked_half(item, _ids(paid_supplier_invoices)) and purchase_facts(item) is not None
