"""Is this bank transaction anchored to a verifikat? (port of src/lib/transactions/is-booked.ts, ported early by
banking.api.01).

Three storage locations can each make a row booked: transactions.journal_entry_id (1:1), invoice_payments /
supplier_invoice_payments (multi-allocation, the row's own pointer NULL) and transaction_voucher_links (bulk-book,
N transactions to one verifikat). The Postgres mirror is public.is_transaction_booked(uuid).
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, Required, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


def _s(value: Any) -> str | None:
  return None if value is None else str(value)


def is_transaction_booked(tx: Mapping[str, Any], payments: Iterable[Mapping[str, Any]] = (), voucher_links: Iterable[Mapping[str, Any]] = ()) -> bool:
  """Whether any of the three anchors names the row (payments/voucher_links filtered on transaction_id == tx.id)."""
  if tx.get("journal_entry_id") is not None:
    return True
  tx_id = _s(tx["id"])
  if any(_s(p.get("transaction_id")) == tx_id for p in payments):
    return True
  return any(_s(v.get("transaction_id")) == tx_id for v in voucher_links)


def get_primary_journal_entry_id(
  tx: Mapping[str, Any], payments: Sequence[Mapping[str, Any]] = (), voucher_links: Sequence[Mapping[str, Any]] = ()
) -> str | None:
  """The verifikat to link to: the row's pointer, else the first voucher link, else the first payment row with a
  verifikat; None when unbooked."""
  if tx.get("journal_entry_id") is not None:
    return _s(tx["journal_entry_id"])
  tx_id = _s(tx["id"])
  link = next((v for v in voucher_links if _s(v.get("transaction_id")) == tx_id), None)
  if link is not None:
    return _s(link["journal_entry_id"])
  payment = next((p for p in payments if _s(p.get("transaction_id")) == tx_id and p.get("journal_entry_id") is not None), None)
  return _s(payment["journal_entry_id"]) if payment is not None else None


def has_bank_line_junction_row(rows: Any) -> bool:
  """Whether an embedded transaction_voucher_links set holds a 'bank_line' row (a slice of the row's bank amount):
  'other' and 'clearing' rows are supplementary anchors."""
  if not isinstance(rows, list):
    return False
  return any((row.get("role") or "bank_line") == "bank_line" for row in rows)


class TransactionBookableVerdict(TypedDict, total=False):
  ok: bool
  code: Literal["TRANSACTION_ALREADY_CATEGORIZED"]
  journalEntryId: str | None
  via: Literal["pointer", "link", "read_error"]


def _refused(journal_entry_id: str | None, via: Literal["pointer", "link", "read_error"]) -> TransactionBookableVerdict:
  return {"ok": False, "code": "TRANSACTION_ALREADY_CATEGORIZED", "journalEntryId": journal_entry_id, "via": via}


async def assert_transaction_bookable(session: AsyncSession, company_id: UUID | str, tx: Mapping[str, Any]) -> TransactionBookableVerdict:
  """May this bank row get a new verifikat? Not when its pointer or a 'bank_line' voucher link names a posted
  verifikat (a reversed one does not count). A failed read fails closed. Pass `transaction_voucher_links` on `tx`
  when the caller embedded them already."""
  links = tx.get("transaction_voucher_links")
  if not isinstance(links, list):
    try:
      async with session.begin_nested():
        rows = (
          await session.execute(
            text("SELECT journal_entry_id, role FROM transaction_voucher_links WHERE company_id = :c AND transaction_id = :t"),
            {"c": company_id, "t": tx["id"]},
          )
        ).all()
    except DBAPIError:
      return _refused(None, "read_error")
    links = [{"journal_entry_id": str(r.journal_entry_id), "role": r.role} for r in rows]

  pointer = _s(tx.get("journal_entry_id"))
  link_ids = [str(row["journal_entry_id"]) for row in links if (row.get("role") or "bank_line") == "bank_line"]
  ids = list(dict.fromkeys(i for i in [pointer, *link_ids] if i))
  if not ids:
    return {"ok": True}

  try:
    async with session.begin_nested():
      entries = (
        await session.execute(
          text("SELECT id, status FROM journal_entries WHERE company_id = :c AND id = ANY(:ids)").bindparams(_IDS), {"c": company_id, "ids": ids}
        )
      ).all()
  except DBAPIError:
    return _refused(None, "read_error")

  posted = {str(e.id) for e in entries if e.status == "posted"}
  if pointer and pointer in posted:
    return _refused(pointer, "pointer")
  linked = next((i for i in link_ids if i in posted), None)
  if linked:
    return _refused(linked, "link")
  return {"ok": True}


type BankRowUndo = Literal["uncategorize", "unlink", "reverse_voucher", "restore"]
"""How a refused row can be opened again:

- uncategorize: the pointer's verifikat is undone by storno (POST /transactions/{id}/uncategorize, or Återför on the
  verifikat), which also runs the payment mirror when that verifikat is a payment.
- unlink: a link to a verifikat that stands on its own is taken off and the verifikat stays posted (Koppla bort).
- reverse_voucher: a row with no pointer, booked inside a samlingsverifikat or through a link: only a storno of the
  verifikat releases it, with every other row that verifikat explains. Also a row only a posted verifikat names.
- restore: an ignored row comes back with Återställ (DELETE /transactions/{id}/ignore)."""


class BankRowRebooking(TypedDict, total=False):
  """decideBankRowRebooking's answer: {outcome: 'open'}, {outcome: 'replace', journalEntryId} or the refusal {outcome:
  'refuse', via, journalEntryId, voucher, replaceable, undo}. `replaceable` says the booking is the row's own, so the door
  may offer to reverse it; `undo` is None after a failed read, where a retry is the answer."""

  outcome: Required[Literal["open", "replace", "refuse"]]
  via: Literal["pointer", "link", "reconciliation", "named", "ignored", "read_error"]
  journalEntryId: str | None
  voucher: str | None
  replaceable: bool
  undo: BankRowUndo | None


class _ReadError(Exception):
  """A gate's read failed: the gates fail closed on it."""


_ANCHOR = "id, status, source_type, source_id, voucher_series, voucher_number"


async def _gate_read(session: AsyncSession, sql: Any, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  try:
    async with session.begin_nested():
      rows = (await session.execute(sql, params)).mappings().all()
  except DBAPIError as err:
    raise _ReadError from err
  return [{key: str(value) if isinstance(value, UUID) else value for key, value in row.items()} for row in rows]


async def _standing_correction_of(session: AsyncSession, company_id: UUID | str, entry_id: str) -> dict[str, Any] | None:
  """The posted correction a reversed verifikat's bank money lives on (public.standing_correction), None when none."""
  [answer] = await _gate_read(session, text("SELECT public.standing_correction(CAST(:e AS uuid)) AS id"), {"e": entry_id})
  if not answer["id"]:
    return None
  rows = await _gate_read(
    session, text(f"SELECT {_ANCHOR} FROM journal_entries WHERE company_id = :c AND id = CAST(:e AS uuid)"), {"c": company_id, "e": answer["id"]}
  )
  return rows[0] if rows else None


async def _read_posted_anchors(
  session: AsyncSession, company_id: UUID | str, tx: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], set[str]]:
  """The posted verifikat a bank row is anchored to: the pointer's, and every other one a 'bank_line' junction row names (in
  link order), then the ids asked about. An anchor at a verifikat no longer posted counts as a link to its standing
  correction: the row's money is on the ledger through that one."""
  links = tx.get("transaction_voucher_links")
  if not isinstance(links, list):
    links = await _gate_read(
      session,
      text("SELECT journal_entry_id, role FROM transaction_voucher_links WHERE company_id = :c AND transaction_id = CAST(:t AS uuid)"),
      {"c": company_id, "t": str(tx["id"])},
    )
  pointer_id = _s(tx.get("journal_entry_id")) or None
  link_ids = list(dict.fromkeys(str(row["journal_entry_id"]) for row in links if (row.get("role") or "bank_line") == "bank_line"))
  ids = list(dict.fromkeys(i for i in [pointer_id, *link_ids] if i))
  if not ids:
    return None, [], set()

  entries = await _gate_read(
    session, text(f"SELECT {_ANCHOR} FROM journal_entries WHERE company_id = :c AND id = ANY(:ids)").bindparams(_IDS), {"c": company_id, "ids": ids}
  )
  posted = {entry["id"]: entry for entry in entries if entry["status"] == "posted"}
  pointer = posted.get(pointer_id) if pointer_id else None
  linked = [posted[i] for i in link_ids if i != pointer_id and i in posted]
  for entry_id in ids:
    if entry_id not in posted:
      correction = await _standing_correction_of(session, company_id, entry_id)
      if correction is not None:
        linked.insert(0, correction)
  return pointer, linked, set(ids)


async def _read_booked_from_rows(
  session: AsyncSession, company_id: UUID | str, transaction_ids: Sequence[Any], checked: set[str] | frozenset[str] = frozenset()
) -> dict[str, list[dict[str, Any]]]:
  """readBookedFromRows: the verifikat that book each bank row as the row they were booked from (source_type
  'bank_transaction', the row as source_id), in one read, keyed by the row's lowercase id: the posted ones, lowest voucher
  number first, then the standing correction of each reversed one not in `checked`. A door posts the verifikat and claims
  the row in a second write; when the claim and its compensating storno both fail, only the verifikat says the row is
  booked. A storno opens the row again, a correction does not."""
  ids = list(dict.fromkeys(str(i) for i in transaction_ids if i))
  by_row: dict[str, list[dict[str, Any]]] = {}
  if not ids:
    return by_row
  found = await _gate_read(
    session,
    text(f"""
      SELECT {_ANCHOR} FROM journal_entries
      WHERE company_id = :c AND source_type = 'bank_transaction' AND source_id = ANY(:ids) AND status IN ('posted', 'reversed')
      ORDER BY voucher_number NULLS LAST, id
    """).bindparams(_IDS),
    {"c": company_id, "ids": ids},
  )
  for entry in found:
    if entry["status"] == "posted":
      by_row.setdefault(entry["source_id"].lower(), []).append(entry)
  for entry in found:
    if entry["status"] == "reversed" and entry["id"] not in checked:
      correction = await _standing_correction_of(session, company_id, entry["id"])
      if correction is not None:
        by_row.setdefault(entry["source_id"].lower(), []).append(correction)
  return by_row


async def _read_naming_entries(session: AsyncSession, company_id: UUID | str, tx: Mapping[str, Any], checked: set[str]) -> list[dict[str, Any]]:
  """_read_booked_from_rows for one row."""
  return (await _read_booked_from_rows(session, company_id, [tx["id"]], checked)).get(str(tx["id"]).lower(), [])


class NamedBankRow(TypedDict):
  journalEntryId: str
  voucher: str | None


async def read_named_bank_rows(
  session: AsyncSession, company_id: UUID | str, transaction_ids: Sequence[Any]
) -> dict[str, NamedBankRow] | Literal["read_error"]:
  """readNamedBankRows: for a door that books a new verifikat on several rows at once (bulk-book's samlingsverifikat), the
  first posted verifikat booked from each row, keyed by the row's lowercase id. Rows nothing names are left out. Ask it
  only for rows no pointer or link anchors: those are the door's own refusal."""
  try:
    by_row = await _read_booked_from_rows(session, company_id, transaction_ids)
  except _ReadError:
    return "read_error"
  return {row: {"journalEntryId": entries[0]["id"], "voucher": _anchor_voucher_label(entries[0])} for row, entries in by_row.items()}


def _anchor_voucher_label(entry: Mapping[str, Any]) -> str | None:
  return format_voucher(entry) if entry["voucher_number"] else None


def bank_row_refusal_code(refusal: Mapping[str, Any], already_booked_code: str) -> str:
  """The code a door answers a refusal with: one for an ignored row and one for a failed read (a retry) on every door; a
  booked row is the door's own code."""
  if refusal["via"] == "ignored":
    return "BANK_ROW_IGNORED"
  if refusal["via"] == "read_error":
    return "BANK_ROW_READ_FAILED"
  return already_booked_code


async def decide_bank_row_rebooking(session: AsyncSession, company_id: UUID | str, tx: Mapping[str, Any], *, replace: bool) -> BankRowRebooking:
  """decideBankRowRebooking (at f55bc8614, ported early by banking.delta.02): the gate a door that books a NEW verifikat on
  a bank row asks first. `tx` carries id, journal_entry_id, reconciliation_method, is_ignored and, when embedded,
  transaction_voucher_links.

  Only the row's OWN booking can be reversed, and only when the caller asks (`replace`): the pointer names a posted
  verifikat booked from this row, the row is not a reconciliation link, and no other posted verifikat books it. Everything
  else refuses: a samlingsverifikat or a 1:N split explains other rows too, and a reconciliation link points at an
  independent verifikat whose storno would be an over-broad rättelse (BFL 5 kap 5 §). An ignored row can carry no verifikat
  and a failed read fails closed."""
  if tx.get("is_ignored"):
    return {"outcome": "refuse", "via": "ignored", "journalEntryId": None, "voucher": None, "replaceable": False, "undo": "restore"}

  def refuse(via: Any, entry: Mapping[str, Any], undo: BankRowUndo, replaceable: bool = False) -> BankRowRebooking:
    return {"outcome": "refuse", "via": via, "journalEntryId": entry["id"], "voucher": _anchor_voucher_label(entry), "replaceable": replaceable, "undo": undo}

  try:
    pointer, linked, checked = await _read_posted_anchors(session, company_id, tx)
    if pointer is None:
      if linked:
        return refuse("link", linked[0], "unlink" if tx.get("reconciliation_method") else "reverse_voucher")
      named = await _read_naming_entries(session, company_id, tx, checked)
      return refuse("named", named[0], "reverse_voucher") if named else {"outcome": "open"}
    if tx.get("reconciliation_method"):
      return refuse("reconciliation", pointer, "unlink")
    own = is_booked_from_row(pointer, tx["id"]) and not linked
    if own and replace:
      named = await _read_naming_entries(session, company_id, tx, checked)
      other = next((entry for entry in named if entry["id"] != pointer["id"]), None)
      return refuse("named", other, "reverse_voucher") if other else {"outcome": "replace", "journalEntryId": pointer["id"]}
    return refuse("pointer", pointer, "uncategorize", own)
  except _ReadError:
    return {"outcome": "refuse", "via": "read_error", "journalEntryId": None, "voucher": None, "replaceable": False, "undo": None}


def is_booked_from_row(entry: Mapping[str, Any], transaction_id: Any) -> bool:
  """The verifikat was booked from this bank row (source_type 'bank_transaction' with the row as source_id): the row's own
  booking, not a link to a verifikat that existed before."""
  return entry.get("source_type") == "bank_transaction" and _s(entry.get("source_id")) == _s(transaction_id)


def get_linked_journal_entry_ids(tx: Mapping[str, Any]) -> list[str]:
  """Every verifikat a row (read with its junction embedded) is anchored to: the pointer, then each bank_line link,
  deduplicated."""
  out: list[str] = []
  if tx.get("journal_entry_id") is not None:
    out.append(str(tx["journal_entry_id"]))
  for link in tx.get("transaction_voucher_links") or []:
    if (link.get("role") or "bank_line") != "bank_line":
      continue
    if str(link["journal_entry_id"]) not in out:
      out.append(str(link["journal_entry_id"]))
  return out


def embedded_voucher_label(link: Mapping[str, Any]) -> str | None:
  """The embedded link's voucher label ("V200"), None without journal_entry or an unnumbered voucher."""
  je = link.get("journal_entry")
  if not je or je.get("voucher_number") is None:
    return None
  return f"{je.get('voucher_series') or ''}{je['voucher_number']}"
