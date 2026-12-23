"""Reading a bank row's anchors (port of src/lib/transactions/is-booked.ts).

Whether a live verifikat books the row is the database's answer, one view for every door: public.bank_row_anchors, read
through public.open_bank_rows, the is_booked column and public.is_transaction_booked. The anchors are
transactions.journal_entry_id (1:1, at a posted verifikat or one a posted correction replaced), transaction_voucher_links
with role 'bank_line' (bulk-book's N rows to one verifikat, and the 1:N split) and invoice_payments /
supplier_invoice_payments (multi-allocation; only older rows are anchored there alone). What follows reads the same anchors
when a door needs to know which verifikat it is: the gates, and the labels a list shows.
"""

from collections.abc import Mapping, Sequence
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


async def has_live_journal_entry_link(session: AsyncSession, company_id: Any, journal_entry_id: Any) -> bool:
  """Whether `journal_entry_id` references a posted verifikat. A reversed/cancelled/draft pointer counts as no live
  link (issue #988), so the caller may overwrite it. Fails closed (True) on a read error. (bank-link.ts's, kept in this
  leaf module: bank_link itself reaches the services that need it.)"""
  if not journal_entry_id:
    return False
  try:
    async with session.begin_nested():
      status = (
        await session.execute(
          text("SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": str(journal_entry_id), "c": company_id}
        )
      ).scalar_one_or_none()
  except DBAPIError:
    return True
  return status == "posted"


class TransactionBookableVerdict(TypedDict, total=False):
  """`journalEntryId` is the posted verifikat that already books the row, None when a read failed. `via` says how: the 1:1
  pointer, a bank_line link, or the verifikat itself, which names the row while no anchor does ('named', then with its
  `voucher` label: the row reads as unbooked everywhere else, so the number is how the person finds it)."""

  ok: bool
  code: Literal["TRANSACTION_ALREADY_CATEGORIZED"]
  journalEntryId: str | None
  via: Literal["pointer", "link", "named", "read_error"]
  voucher: str | None


def _refused(journal_entry_id: str | None, via: Literal["pointer", "link", "named", "read_error"]) -> TransactionBookableVerdict:
  return {"ok": False, "code": "TRANSACTION_ALREADY_CATEGORIZED", "journalEntryId": journal_entry_id, "via": via}


async def assert_transaction_bookable(session: AsyncSession, company_id: UUID | str, tx: Mapping[str, Any]) -> TransactionBookableVerdict:
  """The booking doors' single answer to "may this bank row get a NEW verifikat?". Not when its pointer or a 'bank_line'
  voucher link names a posted verifikat, nor when nothing anchors it but a posted verifikat was booked from it (the claim
  after the posting never landed). An anchor at a verifikat no longer posted does not count, unless a posted correction of
  it stands. A failed read fails closed: a retry is cheap, a second verifikat is a storno. Pass `transaction_voucher_links`
  on `tx` when the caller embedded them already."""
  try:
    pointer, linked = await _read_posted_anchors(session, company_id, tx)
    if pointer is not None:
      return _refused(pointer["id"], "pointer")
    if linked:
      return _refused(linked[0]["id"], "link")
    named = await _read_naming_entries(session, company_id, tx)
  except _ReadError:
    return _refused(None, "read_error")
  if named:
    return {**_refused(named[0]["id"], "named"), "voucher": _anchor_voucher_label(named[0])}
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
  may offer to reverse it; `undo` is None after a failed read, where a retry is the answer. `currency` comes with an open row
  read by decide_bank_row_rebooking_by_id, for a door that takes kronor rows only."""

  outcome: Required[Literal["open", "replace", "refuse"]]
  via: Literal["pointer", "link", "reconciliation", "named", "ignored", "read_error"]
  journalEntryId: str | None
  voucher: str | None
  replaceable: bool
  undo: BankRowUndo | None
  currency: str | None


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
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
  """The posted verifikat a bank row is anchored to: the pointer's, and every other one a 'bank_line' junction row names (in
  link order). An anchor at a verifikat no longer posted counts as a link to its standing correction: the row's money is on
  the ledger through that one."""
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
    return None, []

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
  return pointer, linked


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


async def _read_naming_entries(session: AsyncSession, company_id: UUID | str, tx: Mapping[str, Any]) -> list[dict[str, Any]]:
  """_read_booked_from_rows for one row, without asking again about the verifikat its pointer and its embedded links name,
  whatever a link's role."""
  links = tx.get("transaction_voucher_links")
  anchors = [tx.get("journal_entry_id"), *(link.get("journal_entry_id") for link in (links if isinstance(links, list) else []))]
  checked = {str(i) for i in anchors if i}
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
  """decideBankRowRebooking: the gate a door that books a NEW verifikat on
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
    pointer, linked = await _read_posted_anchors(session, company_id, tx)
    if pointer is None:
      if linked:
        return refuse("link", linked[0], "unlink" if tx.get("reconciliation_method") else "reverse_voucher")
      named = await _read_naming_entries(session, company_id, tx)
      return refuse("named", named[0], "reverse_voucher") if named else {"outcome": "open"}
    if tx.get("reconciliation_method"):
      return refuse("reconciliation", pointer, "unlink")
    own = is_booked_from_row(pointer, tx["id"]) and not linked
    if own and replace:
      named = await _read_naming_entries(session, company_id, tx)
      other = next((entry for entry in named if entry["id"] != pointer["id"]), None)
      return refuse("named", other, "reverse_voucher") if other else {"outcome": "replace", "journalEntryId": pointer["id"]}
    return refuse("pointer", pointer, "uncategorize", own)
  except _ReadError:
    return _rebooking_read_error()


def _rebooking_read_error() -> BankRowRebooking:
  return {"outcome": "refuse", "via": "read_error", "journalEntryId": None, "voucher": None, "replaceable": False, "undo": None}


async def decide_bank_row_rebooking_by_id(session: AsyncSession, company_id: UUID | str, transaction_id: UUID | str, *, replace: bool) -> BankRowRebooking:
  """decideBankRowRebookingById: decide_bank_row_rebooking for a door that holds only the row's id. A row that is not there
  is open: the door's own write refuses it. A failed read refuses."""
  try:
    rows = await _gate_read(
      session,
      text("""
        SELECT t.id, t.currency, t.journal_entry_id, t.reconciliation_method, t.is_ignored,
               coalesce(
                 (SELECT jsonb_agg(jsonb_build_object('journal_entry_id', l.journal_entry_id, 'role', l.role))
                  FROM transaction_voucher_links l WHERE l.transaction_id = t.id),
                 '[]'::jsonb) AS transaction_voucher_links
        FROM transactions t
        WHERE t.id = CAST(:t AS uuid) AND t.company_id = :c
      """),
      {"t": str(transaction_id), "c": company_id},
    )
  except _ReadError:
    return _rebooking_read_error()
  if not rows:
    return {"outcome": "open"}
  rebooking = await decide_bank_row_rebooking(session, company_id, rows[0], replace=replace)
  if rebooking["outcome"] == "open":
    return {**rebooking, "currency": rows[0]["currency"]}
  return rebooking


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
  return format_voucher(je)
