"""The `document_carried_sek(p_company_id, p_side, p_document_id)` RPC (db_objects python_service, module documents),
read by src/lib/bookkeeping/ledger-carried-sek.ts: what a foreign document still carries on the ledger, from the
vouchers linked to it.

The RPC ran as its caller, so RLS hid another company's document from a member; here the caller passes the company it
acts for, and every read is filtered on it.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.live_journal_entry import live_journal_entry

# Past any real invoice: a handful of part payments, a storno or two.
_MAX_PAYMENT_ROWS = 50
_OREN = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class _Side:
  """The tables, columns and ledger of one side. Every field is SQL of this module, never input."""

  document: str
  registration: str
  payments: str
  payment_document: str
  balance: str
  ledger: str


_CUSTOMER = _Side(
  document="invoices",
  registration="journal_entry_id",
  payments="invoice_payments",
  payment_document="invoice_id",
  balance="l.debit_amount - l.credit_amount",
  # 1513 is Skatteverket's share of a ROT/RUT invoice, never the customer's to pay.
  ledger="l.account_number LIKE '151%' AND l.account_number <> '1513'",
)
_SUPPLIER = _Side(
  document="supplier_invoices",
  registration="registration_journal_entry_id",
  payments="supplier_invoice_payments",
  payment_document="supplier_invoice_id",
  balance="l.credit_amount - l.debit_amount",
  ledger="l.account_number LIKE '244%'",
)


def _round(value: Decimal) -> Decimal:
  """SQL ROUND(numeric, 2): half away from zero."""
  return value.quantize(_OREN, rounding=ROUND_HALF_UP)


def _fx_deviation_too_large(sek: Decimal, booked_sek: Decimal) -> bool:
  """The SQL helper fx_deviation_too_large(p_sek, p_booked_sek), on numeric."""
  return abs(sek - booked_sek) > abs(booked_sek) * Decimal("0.10")


def _refuse(reason: str, **details: Any) -> dict[str, Any]:
  return {"ok": False, "reason": reason, **details}


async def document_carried_sek(session: AsyncSession, company_id: UUID, side: str, document_id: UUID) -> dict[str, Any]:
  """What the ledger carries for a customer ('customer') or supplier ('supplier') invoice: `{ok: True, sek}`, or
  `{ok: False, reason}` when its vouchers do not answer that (with expected_sek and ledger_sek on a
  ledger_rate_mismatch)."""
  s = _CUSTOMER if side == "customer" else _SUPPLIER
  params = {"c": company_id, "id": document_id}

  document = (
    await session.execute(
      text(f"""
        SELECT d.{s.registration} AS registration, COALESCE(d.paid_amount, 0) AS paid,
               COALESCE(d.remaining_amount, d.total) AS remaining, d.exchange_rate AS rate
          FROM {s.document} d
         WHERE d.id = :id AND d.company_id = :c
      """),
      params,
    )
  ).one_or_none()
  if document is None:
    return _refuse("document_not_found")
  if document.registration is None:
    return _refuse("no_registration_voucher")

  registration = await live_journal_entry(session, company_id, document.registration)
  if registration.exhausted:
    return _refuse("ledger_history_too_long")
  if registration.entry_id is None:
    return _refuse("registration_voucher_not_live")

  # A registration shared with another document has no line-level link to each.
  shared = await session.execute(
    text(f"SELECT EXISTS (SELECT 1 FROM {s.document} d WHERE d.company_id = :c AND d.{s.registration} = :je AND d.id <> :id)"),
    {**params, "je": document.registration},
  )
  if shared.scalar_one():
    return _refuse("registration_voucher_shared")

  payments = (
    await session.execute(
      text(f"""
        SELECT count(*) AS rows, COALESCE(sum(p.amount), 0) AS paid, count(*) FILTER (WHERE p.journal_entry_id IS NULL) AS unlinked,
               COALESCE(array_agg(DISTINCT p.journal_entry_id) FILTER (WHERE p.journal_entry_id IS NOT NULL), ARRAY[]::uuid[]) AS entries
          FROM {s.payments} p
         WHERE p.company_id = :c AND p.{s.payment_document} = :id
      """),
      params,
    )
  ).one()
  if payments.rows > _MAX_PAYMENT_ROWS:
    return _refuse("ledger_history_too_long")
  if (
    payments.unlinked > 0
    or abs(_round(payments.paid) - _round(document.paid)) > Decimal("0.005")
    or document.registration in payments.entries
    or registration.entry_id in payments.entries
  ):
    return _refuse("payment_history_mismatch")

  live_entries = [registration.entry_id]
  for payment_entry in payments.entries:
    payment = await live_journal_entry(session, company_id, payment_entry)
    if payment.exhausted:
      return _refuse("ledger_history_too_long")
    if payment.entry_id is None:
      return _refuse("payment_voucher_not_posted")
    if payment.entry_id == registration.entry_id:
      return _refuse("payment_history_mismatch")
    live_entries.append(payment.entry_id)

  # A batch voucher settles several documents with no line-level link to each.
  batch = await session.execute(
    text(f"""
      SELECT EXISTS (
        SELECT 1 FROM {s.payments} p
         WHERE p.company_id = :c AND p.journal_entry_id = ANY(:entries) AND p.{s.payment_document} <> :id
      )
    """),
    {**params, "entries": payments.entries},
  )
  if batch.scalar_one():
    return _refuse("payment_voucher_shared")

  # Only vouchers verified in this company above reach the line read.
  carried: Decimal = (
    await session.execute(
      text(f"SELECT ROUND(COALESCE(SUM({s.balance}), 0), 2) FROM journal_entry_lines l WHERE l.journal_entry_id = ANY(:entries) AND {s.ledger}"),
      {"entries": live_entries},
    )
  ).scalar_one()
  if carried <= 0:
    return _refuse("no_liability_left")

  # The ledger is exact, but only for the debt the document describes: a gap to its own rate beyond the limit is a
  # rättelse of the debt, not a rate movement.
  if document.rate is not None and document.rate > 0:
    expected = _round(document.remaining * document.rate)
    if _fx_deviation_too_large(carried, expected):
      return _refuse("ledger_rate_mismatch", expected_sek=expected, ledger_sek=carried)

  return {"ok": True, "sek": carried}
