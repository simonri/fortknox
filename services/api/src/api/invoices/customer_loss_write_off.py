"""The one door to record_invoice_write_off (port of src/lib/customer-loss/write-off-rpc.ts and ids.ts, and of the SQL function itself:
db_objects record_invoice_write_off, python_service).

Accounted granted the function to the service role only, so no signed-in person could record a kundförlust decision by calling it,
whatever CUSTOMER_LOSS_ENABLED says. The services here call record_write_off_for after the route or operation has authenticated the
person, and it makes the check the function used to make for a signed-in caller: the acting person is a member of the company and not a
viewer. That person is recorded as decided_by. Free of the engine, like customer_loss_reversal, so the storno path can reach it.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from hashlib import sha1
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError
from api.common.dates import today_iso_stockholm
from api.common.db import sanctioned
from api.invoices.collections_rows import Row, read_row, read_rows
from api.invoices.customer_loss_amounts import is_receivable_account
from api.invoices.matchable_statuses import is_owed_invoice_status

_CHECK, _PRIVILEGE, _NO_DATA = "23514", "42501", "P0002"
_ZERO = Decimal(0)


def decision_id(invoice_id: str, kind: str, ordinal: int) -> str:
  """The id of the next kundförlust decision of `kind` on an invoice: a name based UUID (RFC 9562 version 5 layout) over the invoice, the
  kind and how many rows of that kind the invoice already has.

  The id is also the voucher's source_id, and journal_entries_customer_loss_live_unique allows one live voucher per source_id. Two
  concurrent clicks on the same invoice therefore compute the same id, and the second fails at the draft insert before a voucher number
  is taken, instead of booking the loss twice."""
  digest = sha1(f"accounted:customer-loss:{invoice_id}:{kind}:{ordinal}".encode(), usedforsecurity=False).digest()
  return str(UUID(bytes=digest[:16], version=5))


async def is_customer_loss_writer(session: AsyncSession, company_id: Any, user_id: Any) -> bool:
  """Whether the person may record kundförlust decisions in the company: a member who is not a viewer."""
  row = await read_row(
    session,
    "SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid) AND role <> 'viewer'",
    c=str(company_id),
    u=str(user_id),
  )
  return row is not None


async def record_write_off_for(session: AsyncSession, company_id: Any, acting_user_id: Any, **decision: Any) -> dict[str, Any]:
  """recordInvoiceWriteOff: record_invoice_write_off for `acting_user_id`, in a savepoint of its own. Raises RpcError, also
  (CUSTOMER_LOSS_FORBIDDEN) for a person who is not a writer in the company."""
  if not await is_customer_loss_writer(session, company_id, acting_user_id):
    raise RpcError("CUSTOMER_LOSS_FORBIDDEN: not a writer in this company", _PRIVILEGE)
  async with session.begin_nested():
    return await record_invoice_write_off(session, company_id=company_id, decided_by=acting_user_id, **decision)


async def record_invoice_write_off(
  session: AsyncSession,
  write_off_id: UUID | str,
  company_id: UUID | str,
  invoice_id: UUID | str,
  kind: str,
  entry_date: date | str,
  amount: Decimal,
  net_amount: Decimal,
  vat_amount: Decimal,
  vat_by_rate: Sequence[Mapping[str, Any]],
  reserve_released: Decimal,
  journal_entry_id: UUID | str | None,
  evidence_document_id: UUID | str | None,
  reason: str,
  case_id: UUID | str | None,
  reverses_id: UUID | str | None,
  decided_by: UUID | str,
) -> dict[str, Any]:
  """The `record_invoice_write_off(...)` RPC: checks the decision against its posted voucher, records it in invoice_write_offs and sets
  the invoice's status. Answers {id, invoice_status}."""
  company, invoice_key, decision = str(company_id), str(invoice_id), str(write_off_id)
  day = str(entry_date)

  invoice = await read_row(
    session,
    """
    SELECT id, status, currency, paid_amount, due_date, journal_entry_id FROM invoices
     WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE
    """,
    i=invoice_key,
    c=company,
  )
  if invoice is None:
    raise RpcError(f"CUSTOMER_LOSS_INVOICE_NOT_FOUND: invoice {invoice_key} not found in company {company}", _NO_DATA)
  if invoice["currency"] not in (None, "SEK"):
    raise RpcError("CUSTOMER_LOSS_CURRENCY_UNSUPPORTED: only SEK invoices", _CHECK)
  entry = await _voucher(session, company, str(journal_entry_id), day) if journal_entry_id is not None else None
  await _check_references(session, company, invoice_key, evidence_document_id, case_id)

  shares: Sequence[Mapping[str, Any]] = vat_by_rate
  reversed_row: Row | None = None
  if kind == "annulled":
    reversed_row = await _annulled_decision(session, company, invoice_key, reverses_id, entry)
    # The annulment undoes exactly what the decision recorded.
    amount, net_amount, vat_amount = reversed_row["amount"], reversed_row["net_amount"], reversed_row["vat_amount"]
    shares, reserve_released = reversed_row["vat_by_rate"], reversed_row["reserve_released"]
  elif entry is not None:
    if entry["source_type"] != "customer_loss" or entry["source_id"] != decision or entry["status"] != "posted":
      raise RpcError("CUSTOMER_LOSS_VOUCHER_MISMATCH: the voucher is not this decision's posted customer_loss voucher", _CHECK)
    _check_reserve_and_receivable(kind, entry["credits"], amount=amount, net=net_amount, released=reserve_released)

  if kind in ("confirmed", "recovered"):
    _check_shares(shares, vat_amount)
    if entry is None:
      # Only a claim that never reached the ledger as a fordran (kontantmetoden) is written off without a voucher, and it has no VAT to
      # take back.
      if vat_amount != 0 or await _claim_on_ledger(session, company, invoice["journal_entry_id"]):
        raise RpcError("CUSTOMER_LOSS_VOUCHER_MISMATCH: a claim on the ledger is written off by a voucher", _CHECK)
    else:
      _check_voucher_vat(kind, entry["credits"], shares)

  status = await _status_after(session, invoice, kind, reversed_row)
  await session.execute(
    text("""
      INSERT INTO invoice_write_offs (id, company_id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, vat_by_rate, reserve_released,
                                      journal_entry_id, evidence_document_id, reason, case_id, reverses_id, decided_by, decided_at)
      VALUES (CAST(:id AS uuid), CAST(:c AS uuid), CAST(:i AS uuid), :kind, CAST(CAST(:day AS text) AS date), :amount, :net, :vat,
              CAST(:shares AS jsonb), :released, CAST(:je AS uuid), CAST(:evidence AS uuid), :reason, CAST(:case_id AS uuid),
              CAST(:reverses AS uuid), CAST(:u AS uuid), clock_timestamp())
    """),
    {
      "id": decision,
      "c": company,
      "i": invoice_key,
      "kind": kind,
      "day": day,
      "amount": amount,
      "net": net_amount,
      "vat": vat_amount,
      "shares": json.dumps([{**share, "vat": _json_number(share["vat"]), "base": _json_number(share["base"])} for share in shares]),
      "released": reserve_released,
      "je": _text(journal_entry_id),
      "evidence": _text(evidence_document_id),
      "reason": reason,
      "case_id": _text(case_id),
      "reverses": _text(reverses_id),
      "u": str(decided_by),
    },
  )
  if status != invoice["status"]:
    async with sanctioned(session, "gnubok.customer_loss_status"):
      await session.execute(text("UPDATE invoices SET status = :s WHERE id = CAST(:i AS uuid)"), {"s": status, "i": invoice_key})
  return {"id": decision, "invoice_status": status}


def _text(value: UUID | str | None) -> str | None:
  return None if value is None else str(value)


def _json_number(value: Any) -> int | float:
  """A share's amount as JSON.stringify wrote it: 250, 199.95."""
  number = float(value)
  return int(number) if number.is_integer() else number


async def _voucher(session: AsyncSession, company_id: str, journal_entry_id: str, day: str) -> Row:
  """The voucher the decision names, with credit less debit per account in `credits`."""
  entry = await read_row(
    session,
    "SELECT status, source_type, source_id, reverses_id, entry_date FROM journal_entries WHERE id = CAST(:e AS uuid) AND company_id = CAST(:c AS uuid)",
    e=journal_entry_id,
    c=company_id,
  )
  if entry is None:
    raise RpcError(f"CUSTOMER_LOSS_VOUCHER_MISMATCH: voucher {journal_entry_id} not found in company {company_id}", _CHECK)
  if entry["entry_date"] != day:
    raise RpcError("CUSTOMER_LOSS_VOUCHER_MISMATCH: the row date must be the voucher date", _CHECK)
  lines = await read_rows(
    session,
    """
    SELECT account_number, sum(credit_amount - debit_amount) AS credit FROM journal_entry_lines
     WHERE journal_entry_id = CAST(:e AS uuid) GROUP BY account_number
    """,
    e=journal_entry_id,
  )
  return {**entry, "credits": {line["account_number"]: line["credit"] for line in lines}}


async def _check_references(
  session: AsyncSession, company_id: str, invoice_id: str, evidence_document_id: UUID | str | None, case_id: UUID | str | None
) -> None:
  if evidence_document_id is not None and not await read_row(
    session,
    "SELECT 1 FROM document_attachments WHERE id = CAST(:d AS uuid) AND company_id = CAST(:c AS uuid)",
    d=str(evidence_document_id),
    c=company_id,
  ):
    raise RpcError(f"CUSTOMER_LOSS_EVIDENCE_NOT_FOUND: document {evidence_document_id} not found in company {company_id}", _CHECK)
  if case_id is not None and not await read_row(
    session,
    "SELECT 1 FROM collection_cases WHERE id = CAST(:k AS uuid) AND company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid)",
    k=str(case_id),
    c=company_id,
    i=invoice_id,
  ):
    raise RpcError(f"CUSTOMER_LOSS_CASE_MISMATCH: case {case_id} is not this invoice's", _CHECK)


async def _annulled_decision(session: AsyncSession, company_id: str, invoice_id: str, reverses_id: UUID | str | None, entry: Row | None) -> Row:
  found = await read_row(
    session,
    """
    SELECT w.*, EXISTS (SELECT 1 FROM invoice_write_offs a WHERE a.reverses_id = w.id) AS annulled FROM invoice_write_offs w
     WHERE w.id = CAST(:r AS uuid) AND w.invoice_id = CAST(:i AS uuid) AND w.company_id = CAST(:c AS uuid)
    """,
    r=_text(reverses_id),
    i=invoice_id,
    c=company_id,
  )
  if found is None or found["kind"] == "annulled" or found["journal_entry_id"] is None:
    raise RpcError("CUSTOMER_LOSS_ANNUL_INVALID: nothing to annul", _CHECK)
  if found["annulled"]:
    raise RpcError("CUSTOMER_LOSS_ANNUL_INVALID: the decision is already annulled", _CHECK)
  if entry is None or entry["source_type"] != "storno" or entry["reverses_id"] != found["journal_entry_id"]:
    raise RpcError("CUSTOMER_LOSS_VOUCHER_MISMATCH: an annulment names the storno of the decision's voucher", _CHECK)
  return found


def _check_reserve_and_receivable(kind: str, booked_credits: Mapping[str, Decimal], *, amount: Decimal, net: Decimal, released: Decimal) -> None:
  """The reserve and receivable lines carry the row's amounts."""
  reserve = booked_credits.get("1519", _ZERO)
  receivable = sum((credit for account, credit in booked_credits.items() if is_receivable_account(account)), _ZERO)
  carried = {"doubtful": (net, _ZERO), "reversed_doubtful": (-net, _ZERO), "confirmed": (-released, amount), "recovered": (_ZERO, _ZERO)}
  if kind in carried and (reserve, receivable) != carried[kind]:
    raise RpcError("CUSTOMER_LOSS_VOUCHER_MISMATCH: the voucher's 1519 and 151x lines do not carry the decision's amounts", _CHECK)


def _is_output_vat_account(account: Any) -> bool:
  return isinstance(account, str) and len(account) == 4 and account.startswith("26") and account.isascii() and account.isdigit()


def _well_formed(share: Mapping[str, Any]) -> bool:
  if not all(key in share for key in ("account", "rate", "vat", "base")) or not _is_output_vat_account(share["account"]):
    return False
  rate, vat, base = (Decimal(str(share[key])) for key in ("rate", "vat", "base"))
  return rate in (25, 12, 6) and vat > 0 and abs(base * rate / 100 - vat) <= Decimal("0.01")


def _check_shares(shares: Sequence[Mapping[str, Any]], vat_amount: Decimal) -> None:
  """The output VAT a konstaterad or recovery row records is what the momsdeklaration reads: well-formed shares that sum to vat_amount,
  each base matching its VAT at its rate."""
  if not all(_well_formed(share) for share in shares) or sum((Decimal(str(share["vat"])) for share in shares), _ZERO) != vat_amount:
    raise RpcError("CUSTOMER_LOSS_VAT_MISMATCH: vat_by_rate does not add up to vat_amount", _CHECK)


def _check_voucher_vat(kind: str, booked_credits: Mapping[str, Decimal], shares: Sequence[Mapping[str, Any]]) -> None:
  """Account by account, what the voucher moved on 26xx: debit for konstaterad, credit for a recovery."""
  sign = -1 if kind == "confirmed" else 1
  recorded: dict[str, Decimal] = {}
  for share in shares:
    recorded[share["account"]] = recorded.get(share["account"], _ZERO) + Decimal(str(share["vat"]))
  booked = {account: sign * credit for account, credit in booked_credits.items() if _is_output_vat_account(account)}
  if any(booked.get(account, _ZERO) != recorded.get(account, _ZERO) for account in booked.keys() | recorded.keys()):
    raise RpcError("CUSTOMER_LOSS_VAT_MISMATCH: the voucher's output VAT lines differ from vat_by_rate", _CHECK)


async def _claim_on_ledger(session: AsyncSession, company_id: str, journal_entry_id: str | None) -> bool:
  if journal_entry_id is None:
    return False
  lines = await read_rows(
    session,
    """
    SELECT l.account_number FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
     WHERE e.id = CAST(:e AS uuid) AND e.company_id = CAST(:c AS uuid) AND e.status = 'posted' AND l.debit_amount > 0
    """,
    e=journal_entry_id,
    c=company_id,
  )
  return any(is_receivable_account(line["account_number"]) for line in lines)


async def _status_after(session: AsyncSession, invoice: Row, kind: str, reversed_row: Row | None) -> str:
  """The invoice's status once the decision stands, or the refusal of a decision its status does not take."""
  status = str(invoice["status"])
  not_open = RpcError(f"CUSTOMER_LOSS_INVOICE_NOT_OPEN: invoice status {status}", _CHECK)
  not_written_off = RpcError(f"CUSTOMER_LOSS_NOT_WRITTEN_OFF: invoice status {status}", _CHECK)
  if kind in ("doubtful", "confirmed"):
    if not is_owed_invoice_status(status):
      raise not_open
    return "written_off" if kind == "confirmed" else status
  if kind == "recovered":
    if status != "written_off":
      raise not_written_off
    return status
  if kind == "reversed_doubtful":
    if status in ("draft", "cancelled"):
      raise not_open
    return status
  if reversed_row is None:
    raise RpcError(f"CUSTOMER_LOSS_KIND_INVALID: {kind}", _CHECK)

  # Undo in order: only the latest live decision on the invoice.
  later = await read_row(
    session,
    """
    SELECT 1 FROM invoice_write_offs w
     WHERE w.invoice_id = CAST(:i AS uuid) AND w.kind <> 'annulled'
       AND w.decided_at > (SELECT r.decided_at FROM invoice_write_offs r WHERE r.id = CAST(:r AS uuid))
       AND NOT EXISTS (SELECT 1 FROM invoice_write_offs a WHERE a.reverses_id = w.id)
     LIMIT 1
    """,
    i=invoice["id"],
    r=reversed_row["id"],
  )
  if later:
    raise RpcError("CUSTOMER_LOSS_ANNUL_NOT_LATEST: a later decision on the invoice must be reversed first", _CHECK)
  if reversed_row["kind"] != "confirmed":
    return status
  if status != "written_off":
    raise not_written_off
  if (invoice["paid_amount"] or 0) > 0:
    return "partially_paid"
  return "overdue" if invoice["due_date"] and invoice["due_date"] < today_iso_stockholm() else "sent"
