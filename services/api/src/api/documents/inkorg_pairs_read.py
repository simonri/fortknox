"""The reads behind the invoice and receipt pairing (src/lib/inkorg/pairs-read.ts, documents.api.07; inkorg_pairs holds
the rule): which arrivals produced each item (arrival_outputs), and the items that came with one item.

Read only. Every query filters by company_id. Raises on a failed read: every caller treats a pairing it could not read
as no pairing. Item ids, arrival ids and supplier invoice ids in the answers' keys and sets are strings; rows keep the
values the database answered.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents import repository
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD, with_document_hold
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES

# Ids per read, as the TS kept each `.in()` filter inside URL limits.
ID_CHUNK = 100
# The items one delivery may hold: a mail carries a handful of attachments.
SIBLINGS_READ = 50

# An item as the pairing and the doors acting on a pair read it: ITEM_COLUMNS, through _held_rows. Every read of a
# pair takes the document's hold: a half a verifikat holds is booked, stamp or not.
ITEM_COLUMNS = (
  "id, status, source, document_id, resend_email_id, channel_context, kind_hint, extracted_data, routed_to_arkiv_at, "
  + f"matched_transaction_id, created_supplier_invoice_id, created_journal_entry_id, {INBOX_ITEM_DOCUMENT_HOLD}"
)

type PairableRow = dict[str, Any]


class InboxPairingReadError(Exception):
  """A pairing read failed (`inbox pairing: <what> failed: <message>`)."""


def _fail(what: str, error: Mapping[str, Any]) -> InboxPairingReadError:
  return InboxPairingReadError(f"inbox pairing: {what} failed: {error.get('message')}")


def _chunked[T](values: Sequence[T], size: int) -> list[Sequence[T]]:
  return [values[i : i + size] for i in range(0, len(values), size)]


def _distinct(values: Iterable[Any]) -> list[str]:
  return list(dict.fromkeys(str(v) for v in values))


def _held_rows(rows: list[dict[str, Any]]) -> list[PairableRow]:
  return [with_document_hold(r) for r in rows]


def _text(value: object) -> str | None:
  return value if isinstance(value, str) and value else None


def _message_id(item: Mapping[str, Any]) -> str | None:
  context = item.get("channel_context")
  return _text(context.get("mail_message_id")) if isinstance(context, Mapping) else None


async def _items(session: AsyncSession, company_id: Any, where: str, params: dict[str, Any], what: str, limit: int | None = None) -> list[PairableRow]:
  sql = f"SELECT {ITEM_COLUMNS} FROM invoice_inbox_items WHERE company_id = :c AND {where}" + (f" LIMIT {int(limit)}" if limit else "")
  read = await repository.fetch(session, sql, {"c": company_id, **params})
  if read.error is not None:
    raise _fail(what, read.error)
  return _held_rows(read.rows)


async def read_pairable_item(session: AsyncSession, company_id: Any, item_id: str) -> PairableRow | None:
  """One item as the doors acting on a pair read it, or None. Raises on a failed read."""
  read = await repository.fetch(
    session,
    f"SELECT {ITEM_COLUMNS} FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = :c",
    {"id": str(item_id), "c": company_id},
  )
  if read.error is not None:
    raise repository.RpcError(str(read.error.get("message")), str(read.error.get("code") or "P0001"))
  rows = _held_rows(read.rows)
  return rows[0] if rows else None


async def _arrival_outputs(session: AsyncSession, company_id: Any, column: str, ids: Sequence[str], what: str) -> list[dict[str, Any]]:
  read = await repository.fetch(
    session,
    f"SELECT arrival_id, output_id FROM arrival_outputs WHERE company_id = :c AND output_kind = 'inbox_item' AND {column} = ANY(CAST(:ids AS uuid[]))",
    {"c": company_id, "ids": list(ids)},
  )
  if read.error is not None:
    raise _fail(what, read.error)
  return read.rows


async def read_arrival_ids(session: AsyncSession, company_id: Any, item_ids: Iterable[Any]) -> dict[str, list[str]]:
  """The arrivals that produced each of `item_ids`, by item id; items without one are absent."""
  out: dict[str, list[str]] = {}
  for ids in _chunked(_distinct(item_ids), ID_CHUNK):
    for row in await _arrival_outputs(session, company_id, "output_id", ids, "arrival read"):
      out.setdefault(str(row["output_id"]), []).append(str(row["arrival_id"]))
  return out


class RegisteredStates(TypedDict):
  """Where the inbox items registered as supplier invoices stand, by item id."""

  # The supplier invoice can still take a payment: the receipt waits with it (inkorg_pairs awaiting_payment).
  awaiting_payment: set[str]
  # The supplier invoice is paid: a booked half (inkorg_pairs pair_with_booked_halves).
  paid: set[str]
  # The payment verifikat of each paid one, when the invoice names it.
  payment_entry: dict[str, str]


async def read_registered_states(session: AsyncSession, company_id: Any, items: Iterable[Mapping[str, Any]]) -> RegisteredStates:
  """Where each of `items` registered as a supplier invoice stands: still able to take a payment (registered,
  approved, overdue or partly paid: the statuses a bank row may still be matched to), or paid. One read per hundred
  such items."""
  items_by_supplier_invoice: dict[str, list[str]] = {}
  for item in items:
    supplier_invoice_id = item.get("created_supplier_invoice_id")
    if not supplier_invoice_id or item.get("created_journal_entry_id") or item.get("routed_to_arkiv_at"):
      continue
    items_by_supplier_invoice.setdefault(str(supplier_invoice_id), []).append(str(item["id"]))
  out: RegisteredStates = {"awaiting_payment": set(), "paid": set(), "payment_entry": {}}
  payable = set(MATCHABLE_SUPPLIER_INVOICE_STATUSES)
  for ids in _chunked(list(items_by_supplier_invoice), ID_CHUNK):
    read = await repository.fetch(
      session,
      "SELECT id, status, payment_journal_entry_id FROM supplier_invoices WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))",
      {"c": company_id, "ids": list(ids)},
    )
    if read.error is not None:
      raise _fail("supplier invoice status read", read.error)
    for row in read.rows:
      for item_id in items_by_supplier_invoice.get(str(row["id"]), []):
        if (row["status"] or "") in payable:
          out["awaiting_payment"].add(item_id)
        if row["status"] == "paid":
          out["paid"].add(item_id)
          if row["payment_journal_entry_id"]:
            out["payment_entry"][item_id] = str(row["payment_journal_entry_id"])
  return out


async def read_arrival_outputs(session: AsyncSession, company_id: Any, arrival_ids: Iterable[Any]) -> dict[str, list[str]]:
  """The other outputs of `arrival_ids` (each arrival's inbox items), by item id: the items that came with an open
  item through an arrival."""
  out: dict[str, list[str]] = {}
  for ids in _chunked(_distinct(arrival_ids), ID_CHUNK):
    for row in await _arrival_outputs(session, company_id, "arrival_id", ids, "arrival outputs read"):
      out.setdefault(str(row["output_id"]), []).append(str(row["arrival_id"]))
  return out


async def read_deliveries_of(
  session: AsyncSession, company_id: Any, items: Sequence[PairableRow], arrival_outputs: Mapping[str, Sequence[str]]
) -> list[PairableRow]:
  """The items of the deliveries `items` came in, read from the table: the attachments of their inbound mails and
  hunted messages and the items of the arrivals named in `arrival_outputs`, with the document's reading standing in for
  an item that has none (the list's stand-in). For a door that has the open items only (the Att göra count)."""
  mail_ids = _distinct(m for m in (_text(item.get("resend_email_id")) for item in items) if m)
  message_ids = _distinct(m for m in (_message_id(item) for item in items) if m)
  rows: dict[str, PairableRow] = {str(item["id"]): item for item in items}

  def add(found: list[PairableRow]) -> None:
    for row in found:
      rows.setdefault(str(row["id"]), row)

  for ids in _chunked(mail_ids, ID_CHUNK):
    add(await _items(session, company_id, "resend_email_id = ANY(CAST(:ids AS text[]))", {"ids": list(ids)}, "mail siblings read"))
  for ids in _chunked(message_ids, ID_CHUNK):
    add(await _items(session, company_id, "channel_context->>'mail_message_id' = ANY(CAST(:ids AS text[]))", {"ids": list(ids)}, "message siblings read"))
  missing = [item_id for item_id in (str(k) for k in arrival_outputs) if item_id not in rows]
  for ids in _chunked(missing, ID_CHUNK):
    add(await _items(session, company_id, "id = ANY(CAST(:ids AS uuid[]))", {"ids": list(ids)}, "arrival siblings read"))
  return await _with_document_readings(session, company_id, list(rows.values()))


async def _with_document_readings(session: AsyncSession, company_id: Any, rows: list[PairableRow]) -> list[PairableRow]:
  """The reading the list shows for an item routed in before its own landed: the document's (the same stand-in as GET
  /items)."""
  unread = [str(row["document_id"]) for row in rows if row.get("extracted_data") is None and row.get("document_id")]
  if not unread:
    return rows
  read = await repository.fetch(
    session,
    "SELECT id, extracted_data FROM document_attachments WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))",
    {"c": company_id, "ids": unread},
  )
  if read.error is not None:
    raise _fail("document reading read", read.error)
  reading_of = {str(d["id"]): d["extracted_data"] for d in read.rows}
  return [
    {**row, "extracted_data": reading_of[str(row["document_id"])]}
    if row.get("extracted_data") is None and row.get("document_id") and reading_of.get(str(row["document_id"])) is not None
    else row
    for row in rows
  ]


class DeliverySiblings(TypedDict):
  items: list[PairableRow]
  # The arrivals each item was read through, by item id, for pair_inbox_items.
  arrival_ids: dict[str, list[str]]


async def read_delivery_siblings(session: AsyncSession, company_id: Any, item: PairableRow) -> DeliverySiblings:
  """The items that came in the same delivery as `item`, the item itself included: the other outputs of its arrivals,
  the other attachments of its inbound mail and of its hunted message. With the arrivals each was read through, for
  pair_inbox_items."""
  item_id = str(item["id"])
  arrival_ids: dict[str, list[str]] = {}
  own_arrivals = (await read_arrival_ids(session, company_id, [item_id])).get(item_id, [])
  ids: dict[str, None] = {}

  if own_arrivals:
    arrival_ids[item_id] = own_arrivals
    read = await repository.fetch(
      session,
      "SELECT arrival_id, output_id FROM arrival_outputs "
      + f"WHERE company_id = :c AND output_kind = 'inbox_item' AND arrival_id = ANY(CAST(:ids AS uuid[])) LIMIT {SIBLINGS_READ}",
      {"c": company_id, "ids": own_arrivals},
    )
    if read.error is not None:
      raise _fail("arrival outputs read", read.error)
    for row in read.rows:
      output_id = str(row["output_id"])
      if output_id == item_id:
        continue
      ids[output_id] = None
      arrival_ids.setdefault(output_id, []).append(str(row["arrival_id"]))

  by_key: list[PairableRow] = []
  mail_id = _text(item.get("resend_email_id"))
  if mail_id:
    by_key.extend(await _items(session, company_id, "resend_email_id = :m", {"m": mail_id}, "mail siblings read", SIBLINGS_READ))
  message_id = _message_id(item)
  if message_id:
    by_key.extend(await _items(session, company_id, "channel_context->>'mail_message_id' = :m", {"m": message_id}, "message siblings read", SIBLINGS_READ))

  known = {item_id, *(str(row["id"]) for row in by_key)}
  missing = [i for i in ids if i not in known]
  by_arrival: list[PairableRow] = []
  if missing:
    by_arrival = await _items(session, company_id, "id = ANY(CAST(:ids AS uuid[]))", {"ids": missing}, "arrival siblings read")

  seen: set[str] = set()
  rows: list[PairableRow] = []
  for row in [item, *by_key, *by_arrival]:
    if str(row["id"]) in seen:
      continue
    seen.add(str(row["id"]))
    rows.append(row)
  return {"items": await _with_document_readings(session, company_id, rows), "arrival_ids": arrival_ids}
