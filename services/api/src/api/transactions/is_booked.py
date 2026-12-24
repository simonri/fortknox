"""Is this bank transaction anchored to a verifikat? (port of src/lib/transactions/is-booked.ts, ported early by
banking.api.01).

Three storage locations can each make a row booked: transactions.journal_entry_id (1:1), invoice_payments /
supplier_invoice_payments (multi-allocation, the row's own pointer NULL) and transaction_voucher_links (bulk-book,
N transactions to one verifikat). The Postgres mirror is public.is_transaction_booked(uuid).
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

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


def bank_row_refusal_code(refusal: Mapping[str, Any], already_booked_code: str) -> str:
  """bankRowRefusalCode: one code for an ignored row and one for a failed read (a retry) on every door; a booked row is
  the door's own code. Behaving PortStub (the TS body) with decide_bank_row_rebooking."""
  if refusal["via"] == "ignored":
    return "BANK_ROW_IGNORED"
  if refusal["via"] == "read_error":
    return "BANK_ROW_READ_FAILED"
  return already_booked_code


async def decide_bank_row_rebooking(session: AsyncSession, company_id: UUID | str, tx: Mapping[str, Any], *, replace: bool) -> dict[str, Any]:
  """decideBankRowRebooking: the gate a door that books a NEW verifikat on a bank row asks first: {outcome: 'open'} or
  {outcome: 'refuse', via, journalEntryId}. Behaving PortStub (PLAN 4.10), needed by purchasing.delta.08
  (match_expense_payout, which never replaces): an ignored row and a posted pointer or bank_line link refuse, a failed
  read fails closed. banking.delta.17 ports the whole gate (standing corrections, verifikat that only name the row)."""
  if replace:
    raise PortStub("src/lib/transactions/is-booked.ts:decideBankRowRebooking(replace)")
  if tx.get("is_ignored"):
    return {"outcome": "refuse", "via": "ignored", "journalEntryId": None}
  verdict = await assert_transaction_bookable(session, company_id, tx)
  if verdict["ok"]:
    return {"outcome": "open"}
  return {"outcome": "refuse", "via": verdict["via"], "journalEntryId": verdict["journalEntryId"]}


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
