"""The pairings the Inkorg shows (api.documents.inkorg_pairs holds the rules), for the doors that show or count inbox
items: the list (GET /items, which has every item) and the Att göra count (which has the open ones and reads their
deliveries here). Port of src/lib/operations/inbox-pairings.ts, ported early by purchasing.delta.06.

  - an invoice and its receipt, both still in the inbox, or the invoice registered and unpaid: one row, the receipt its
    companion;
  - an open half whose other half is booked already: the companion of that booking, with the verifikat it is on, its
    voucher label and whether its period is locked. Never a purchase of its own: it is only ever added to that verifikat.

Read only; every query filters by company_id. Raises on a failed read: the callers answer without pairs then.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.documents import repository
from api.documents.inkorg_pairs import may_be_booked_half, may_pair, pair_inbox_items, pair_with_booked_halves, purchase_facts
from api.documents.inkorg_pairs_read import RegisteredStates, read_arrival_ids, read_arrival_outputs, read_deliveries_of, read_registered_states
from api.transactions.inbox_underlag import locked_journal_entry_ids

_ID_CHUNK = 100

# An item as the pairing reads it, with the list's booked-row enrichment when there is one.
type ListedItem = Mapping[str, Any]


def _delivery_keys_of(item: ListedItem) -> list[str]:
  keys: list[str] = []
  mail = item.get("resend_email_id")
  if isinstance(mail, str) and mail:
    keys.append(f"email:{mail}")
  context = item.get("channel_context")
  message = context.get("mail_message_id") if isinstance(context, Mapping) else None
  if isinstance(message, str) and message:
    keys.append(f"message:{message}")
  return keys


def _entry_of_booked_half(item: ListedItem, payment_entry: Mapping[str, str]) -> str | None:
  """The verifikat a booked half is on: its own, its matched row's, or its supplier invoice's payment."""
  for key in ("created_journal_entry_id", "matched_transaction_journal_entry_id", "document_journal_entry_id"):
    if item.get(key) is not None:
      return str(item[key])
  return payment_entry.get(str(item["id"]))


async def _read_entries(session: AsyncSession, company_id: Any, entry_ids: Iterable[str]) -> tuple[dict[str, str], set[str]]:
  """Voucher labels and period locks of the verifikat booked halves are on."""
  voucher: dict[str, str] = {}
  ids = list(dict.fromkeys(entry_ids))
  if not ids:
    return voucher, set()
  for i in range(0, len(ids), _ID_CHUNK):
    read = await repository.fetch(
      session,
      "SELECT id, voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
      {"c": str(company_id), "ids": ids[i : i + _ID_CHUNK]},
    )
    if read.error is not None:
      raise RuntimeError(f"inbox pairing: verifikat read failed: {read.error.get('message')}")
    for row in read.rows:
      label = format_voucher(row)
      if label != "-":
        voucher[str(row["id"])] = label
  return voucher, await locked_journal_entry_ids(session, company_id, ids)


async def read_inbox_pairings(
  session: AsyncSession, company_id: Any, items: Sequence[ListedItem], *, read_deliveries: bool = False
) -> dict[str, dict[str, Any]]:
  """Every pairing among `items`, by item id. `items` is the whole list (the list door), or only open items when
  `read_deliveries` is set: then the rest of their deliveries is read here."""
  out: dict[str, dict[str, Any]] = {}
  open_ = [dict(item) for item in items if may_pair(dict(item))]
  if not open_:
    return out

  # The arrivals behind the open items, and every item those arrivals produced.
  own_arrivals = await read_arrival_ids(session, company_id, [item["id"] for item in open_])
  arrival_outputs = await read_arrival_outputs(session, company_id, [a for ids in own_arrivals.values() for a in ids])
  arrival_ids = {**arrival_outputs, **own_arrivals}

  # The rest of their deliveries: the list has them already; the count reads them.
  universe = await read_deliveries_of(session, company_id, open_, arrival_outputs) if read_deliveries else [dict(item) for item in items]

  # Only items that share a delivery with an open one can pair at all.
  open_keys = {key for item in open_ for key in _delivery_keys_of(item)}
  related = [item for item in universe if str(item["id"]) in arrival_ids or any(key in open_keys for key in _delivery_keys_of(item))]

  # An open receipt is the only half a registered invoice can be paired with.
  def open_receipt(item: dict[str, Any]) -> bool:
    facts = purchase_facts(item) if may_pair(item) else None
    return facts is not None and facts["kind"] == "receipt"

  states: RegisteredStates = {"awaiting_payment": set(), "paid": set(), "payment_entry": {}}
  if any(open_receipt(item) for item in related):
    states = await read_registered_states(session, company_id, related)

  pairable = [item for item in related if may_pair(item, states["awaiting_payment"])]
  pairs = pair_inbox_items(pairable, {"arrival_ids": arrival_ids, "awaiting_payment": states["awaiting_payment"]})
  for item_id, pairing in pairs.items():
    out[item_id] = dict(pairing)

  booked_halves = [item for item in related if may_be_booked_half(item, states["paid"])]
  if not booked_halves:
    return out
  companions = pair_with_booked_halves(
    [*pairable, *booked_halves], {"arrival_ids": arrival_ids, "paired": set(pairs), "paid_supplier_invoices": states["paid"]}
  )
  if not companions:
    return out

  by_id = {str(item["id"]): item for item in related}
  entry_of = {c["booked_item_id"]: _entry_of_booked_half(by_id[c["booked_item_id"]], states["payment_entry"]) for c in companions.values()}
  voucher, locked = await _read_entries(session, company_id, [e for e in entry_of.values() if e])
  for item_id, companion in companions.items():
    entry_id = entry_of[companion["booked_item_id"]]
    out[item_id] = {
      **companion,
      "journal_entry_id": entry_id,
      "voucher": voucher.get(entry_id) if entry_id else None,
      "locked": entry_id in locked if entry_id else False,
    }
  return out
