"""Port of the kvittning RPCs (db_objects parties/python_service, both SECURITY DEFINER plpgsql):

- `book_counterparty_setoff`: Dr 244x / Cr 151x between a customer invoice and a supplier invoice of the same party
  (3740 for a sub-krona gap to what the customer invoice owes), both remaining amounts, a payment row on each side and
  the counterparty_setoffs row.
- `reverse_counterparty_setoff`: the set-off side of a storno of that verifikat.

Every refusal returns `{ok: False, code, details?}` before anything is written, in the SQL's order. Each call runs in
one savepoint, so an exception part-way rolls back everything it wrote, as the plpgsql function did.

The verifikat goes through api.bookkeeping.engine (create_draft_entry, then commit_entry), as match_batch_allocate's
does and with the same recorded differences (DECISIONS reconciliation.tests.01). A second booking of one set-off id
fails there with BookkeepingDatabaseError (pgCode 23505, journal_entries_counterparty_setoff_live_unique).

Actor: a session with a signed-in user is that user and `user_id` is ignored; a backend session (no user, actor_type
system or cron) is the service role and takes `user_id`; a session with no context is refused.
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.ore_rounding import ore_settlement_residual
from api.bookkeeping.voucher_series_resolver import resolve_default_series_for_source
from api.common.business_event_links import link_business_events_to_draft
from api.common.db.context import current_db_context
from api.common.link_basis import resolve_link_basis
from api.dimensions.service import coerce_dimensions_bag
from api.documents.carried_sek import document_carried_sek
from api.parties.rpc import canonical_party_id

_ZERO = Decimal(0)
_ORE = Decimal("0.01")
_HALF_ORE = Decimal("0.005")
_BACKEND_ACTORS = ("system", "cron")
_CUSTOMER_OPEN = ("sent", "overdue", "partially_paid")
_SUPPLIER_OPEN = ("registered", "approved", "overdue", "partially_paid")

_RECEIVABLE = """
  SELECT l.account_number FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
   WHERE je.id = :je AND je.company_id = :c AND je.status = 'posted' AND l.account_number ~ '^151[0-9]$'
     AND l.account_number NOT IN ('1513', '1519') AND l.debit_amount > 0
   ORDER BY l.debit_amount DESC, l.account_number LIMIT 1
"""
_PAYABLE = """
  SELECT l.account_number FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
   WHERE je.id = :je AND je.company_id = :c AND je.status = 'posted' AND l.account_number ~ '^244[0-9]$'
     AND l.credit_amount > 0
   ORDER BY l.credit_amount DESC, l.account_number LIMIT 1
"""
# Entered at the bank, in a payment file not cancelled, or in an open payment order (isOpenPaymentOrder).
_PAYMENT_IN_FLIGHT = """
  SELECT EXISTS (
    SELECT 1 FROM supplier_payment_batch_items bi
      JOIN supplier_payment_batches b ON b.id = bi.batch_id AND b.company_id = bi.company_id
     WHERE bi.company_id = :c AND bi.supplier_invoice_id = :si AND b.status = 'created'
  ) OR EXISTS (
    SELECT 1 FROM payment_orders po
     WHERE po.company_id = :c AND po.supplier_invoice_id = :si
       AND (po.status IN ('draft', 'approved', 'submitted', 'awaiting_signature', 'awaiting_second_signer', 'accepted')
            OR (po.status = 'executed' AND po.supplier_invoice_payment_id IS NULL))
  )
"""


def _refused(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  return {"ok": False, "code": code} if details is None else {"ok": False, "code": code, "details": details}


def _round2(value: Decimal) -> Decimal:
  """`round(x, 2)` on numeric: half away from zero."""
  return value.quantize(_ORE, rounding=ROUND_HALF_UP)


def _has_ore(value: Decimal) -> bool:
  return value != value.to_integral_value()


async def _one(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any] | None:
  row = (await session.execute(text(sql), params)).mappings().one_or_none()
  return dict(row) if row is not None else None


async def _scalar(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one_or_none()


async def _writing_caller(session: AsyncSession, company_id: UUID, user_id: UUID | None) -> UUID | None:
  """The caller when it is a member of the company who may write, else None."""
  ctx = current_db_context(session)
  caller: UUID | None = None
  if ctx is not None and ctx.user_id is not None:
    caller = ctx.user_id
  elif ctx is not None and ctx.actor_type in _BACKEND_ACTORS:
    caller = user_id
  if caller is None:
    return None
  return await _scalar(session, "SELECT user_id FROM company_members WHERE company_id = :c AND user_id = :u AND role <> 'viewer'", c=company_id, u=caller)


async def _today(session: AsyncSession) -> date:
  return await _scalar(session, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date")


async def book_counterparty_setoff(
  session: AsyncSession,
  company_id: UUID,
  setoff_id: UUID | None,
  invoice_id: UUID | None,
  supplier_invoice_id: UUID | None,
  amount: Decimal | None,
  setoff_date: date | None,
  note: str | None = None,
  user_id: UUID | None = None,
  event_ids: Sequence[UUID | str] | None = None,
  event_mode: str | None = None,
) -> dict[str, Any]:
  """The RPC (the actor type and label it was passed are the session's own). `event_ids`, the posting port's
  counterparty.set_off event, are linked to the draft before its number is drawn."""
  async with session.begin_nested():
    return await _book(session, company_id, setoff_id, invoice_id, supplier_invoice_id, amount, setoff_date, note, user_id, event_ids, event_mode)


async def _book(
  session: AsyncSession,
  company_id: UUID,
  setoff_id: UUID | None,
  invoice_id: UUID | None,
  supplier_invoice_id: UUID | None,
  amount: Decimal | None,
  setoff_date: date | None,
  note: str | None,
  user_id: UUID | None,
  event_ids: Sequence[UUID | str] | None,
  event_mode: str | None,
) -> dict[str, Any]:
  caller = await _writing_caller(session, company_id, user_id)
  if caller is None:
    return _refused("SETOFF_FORBIDDEN")

  if setoff_id is None or invoice_id is None or supplier_invoice_id is None:
    return _refused("SETOFF_INVALID_REQUEST")
  if amount is None or amount <= 0 or amount != _round2(amount):
    return _refused("SETOFF_INVALID_AMOUNT", {"amount": amount})
  note = (note or "").strip(" ") or None
  if note is not None and len(note) > 500:
    return _refused("SETOFF_INVALID_REQUEST", {"field": "note"})

  # The invoice first, then the supplier invoice: every caller locks in this order.
  invoice = await _one(session, "SELECT * FROM invoices WHERE id = :id AND company_id = :c FOR UPDATE", id=invoice_id, c=company_id)
  if invoice is None:
    return _refused("SETOFF_INVOICE_NOT_FOUND", {"invoice_id": invoice_id})
  supplier_invoice = await _one(session, "SELECT * FROM supplier_invoices WHERE id = :id AND company_id = :c FOR UPDATE", id=supplier_invoice_id, c=company_id)
  if supplier_invoice is None:
    return _refused("SETOFF_SUPPLIER_INVOICE_NOT_FOUND", {"supplier_invoice_id": supplier_invoice_id})

  refusal = _ineligible(invoice, supplier_invoice)
  if refusal is not None:
    return refusal

  customer = await _one(session, "SELECT name, party_id FROM customers WHERE id = :id AND company_id = :c", id=invoice["customer_id"], c=company_id)
  supplier_party_id = await _scalar(
    session, "SELECT party_id FROM suppliers WHERE id = :id AND company_id = :c", id=supplier_invoice["supplier_id"], c=company_id
  )
  customer_party = await canonical_party_id(session, customer["party_id"]) if customer and customer["party_id"] else None
  supplier_party = await canonical_party_id(session, supplier_party_id) if supplier_party_id else None
  if customer_party is None or supplier_party is None:
    return _refused("SETOFF_NO_PARTY", {"customer_party": customer_party is not None, "supplier_party": supplier_party is not None})
  if customer_party != supplier_party:
    return _refused("SETOFF_PARTY_MISMATCH")

  if await _scalar(session, "SELECT EXISTS (SELECT 1 FROM collection_cases WHERE company_id = :c AND invoice_id = :i AND is_open)", c=company_id, i=invoice_id):
    return _refused("SETOFF_COLLECTION_OPEN", {"invoice_id": invoice_id})
  if supplier_invoice["bank_entered_at"] is not None or await _scalar(session, _PAYMENT_IN_FLIGHT, c=company_id, si=supplier_invoice_id):
    return _refused("SETOFF_PAYMENT_IN_FLIGHT", {"supplier_invoice_id": supplier_invoice_id})

  invoice_remaining = _round2(invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"])
  supplier_remaining = _round2(supplier_invoice["remaining_amount"] if supplier_invoice["remaining_amount"] is not None else supplier_invoice["total"])
  # A set-off within a krona of what the customer invoice still owes settles it in full and 3740 carries the gap. The
  # supplier side stays exact: its rounding is an item inside its total.
  ore = ore_settlement_residual(invoice_remaining, amount)
  invoice_applied = invoice_remaining if ore != 0 else amount
  if (amount > invoice_remaining and ore == 0) or amount > supplier_remaining:
    return _refused(
      "SETOFF_AMOUNT_EXCEEDS_REMAINING", {"amount": amount, "invoice_remaining": invoice_remaining, "supplier_invoice_remaining": supplier_remaining}
    )
  # The öresavrundning the issue verifikat already booked. On a set-off that settles the invoice in full 151x gives up
  # what it carries and 3740 takes only the rest, so the rounding is not booked twice and 151x ends at zero.
  booked_ore = _ZERO
  settles_in_full = ore != 0 or amount == invoice_remaining
  if settles_in_full and invoice_remaining > _HALF_ORE and (_has_ore(invoice_remaining) or _has_ore(_round2(invoice["total"] or _ZERO))):
    carried = await document_carried_sek(session, company_id, "customer", invoice_id)
    if carried["ok"]:
      booked_ore = ore_settlement_residual(invoice_remaining, carried["sek"])
  receivable_cleared = _round2(invoice_applied - booked_ore)
  ore = _round2(ore - booked_ore)

  if setoff_date is None or setoff_date > await _today(session):
    return _refused("SETOFF_DATE_INVALID", {"reason": "future", "setoff_date": setoff_date})
  if setoff_date < invoice["invoice_date"] or setoff_date < supplier_invoice["invoice_date"]:
    return _refused("SETOFF_DATE_INVALID", {"reason": "before_invoice", "setoff_date": setoff_date})

  period = await _one(
    session,
    """SELECT id, is_closed, locked_at FROM fiscal_periods
        WHERE company_id = :c AND :d BETWEEN period_start AND period_end ORDER BY period_start DESC LIMIT 1""",
    c=company_id,
    d=setoff_date,
  )
  if period is None:
    return _refused("SETOFF_NO_FISCAL_PERIOD", {"setoff_date": setoff_date})
  settings = await _one(
    session, "SELECT bookkeeping_locked_through, default_voucher_series_per_source_type FROM company_settings WHERE company_id = :c", c=company_id
  )
  locked_through = settings["bookkeeping_locked_through"] if settings else None
  if period["is_closed"] or period["locked_at"] is not None or (locked_through is not None and setoff_date <= locked_through):
    return _refused("SETOFF_PERIOD_LOCKED", {"setoff_date": setoff_date, "fiscal_period_id": period["id"], "locked_through": locked_through})

  receivable = await _scalar(session, _RECEIVABLE, je=invoice["journal_entry_id"], c=company_id)
  if receivable is None:
    return _refused("SETOFF_LEDGER_MISMATCH", {"side": "customer", "journal_entry_id": invoice["journal_entry_id"]})
  payable = await _scalar(session, _PAYABLE, je=supplier_invoice["registration_journal_entry_id"], c=company_id)
  if payable is None:
    return _refused("SETOFF_LEDGER_MISMATCH", {"side": "supplier", "journal_entry_id": supplier_invoice["registration_journal_entry_id"]})

  # A self-billed sale has no own number; a supplier invoice without a printed one is named by its löpnummer.
  invoice_number = invoice["invoice_number"] or invoice["external_invoice_number"] or ""
  supplier_number = supplier_invoice["supplier_invoice_number"] or f"ankomstnr {supplier_invoice['arrival_number']}"
  description = f"Kvittning kundfaktura {invoice_number} mot leverantörsfaktura {supplier_number}"
  if customer and customer["name"]:
    description += f", {customer['name']}"
  invoice_dims = coerce_dimensions_bag(invoice["default_dimensions"]) or {}
  supplier_dims = coerce_dimensions_bag(supplier_invoice["default_dimensions"]) or {}

  def line(account: str, debit: Decimal, credit: Decimal, line_description: str, dimensions: dict[str, Any]) -> dict[str, Any]:
    return {
      "account_number": account,
      "debit_amount": debit,
      "credit_amount": credit,
      "currency": "SEK",
      "line_description": line_description[:200],
      "dimensions": dimensions,
    }

  lines = [
    line(payable, amount, _ZERO, f"Leverantörsfaktura {supplier_number}", supplier_dims),
    line(receivable, _ZERO, receivable_cleared, f"Kundfaktura {invoice_number}", invoice_dims),
  ]
  if ore != 0:
    # Set off less than owed = Dr 3740 (förlust), more = Cr 3740 (vinst); 3740 carries no VAT.
    lines.append(line("3740", max(ore, _ZERO), max(-ore, _ZERO), "Öresavrundning", invoice_dims))

  series = resolve_default_series_for_source(settings, "counterparty_setoff")
  draft = await engine.create_draft_entry(
    session,
    company_id,
    caller,
    {
      "fiscal_period_id": str(period["id"]),
      "entry_date": setoff_date.isoformat(),
      "description": description[:500],
      "source_type": "counterparty_setoff",
      "source_id": str(setoff_id),
      "voucher_series": series,
      "lines": lines,
    },
    # The RPC never ran the registry validation of a bag: it copies the invoices' stored bags (coerced).
    replay_dimensions=True,
  )
  entry_id = UUID(str(draft["id"]))
  await link_business_events_to_draft(session, company_id, entry_id, event_ids, "produced", event_mode)
  committed = await engine.commit_entry(session, company_id, caller, str(entry_id))

  paid_at = datetime.combine(setoff_date, time(12), tzinfo=UTC)
  link_basis = await resolve_link_basis(session, "user_created")

  invoice_paid = _round2((invoice["paid_amount"] or _ZERO) + invoice_applied)
  invoice_left = max(_ZERO, _round2(invoice_remaining - invoice_applied))
  invoice_status = "paid" if invoice_left <= 0 else "partially_paid"
  await session.execute(
    text("""
      UPDATE invoices SET status = :status, paid_at = CASE WHEN :status = 'paid' THEN :paid_at ELSE paid_at END,
             paid_amount = :paid, remaining_amount = :left, updated_at = now()
       WHERE id = :id AND company_id = :c
    """),
    {"status": invoice_status, "paid_at": paid_at, "paid": invoice_paid, "left": invoice_left, "id": invoice_id, "c": company_id},
  )
  invoice_payment_id = await _scalar(
    session,
    """INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, exchange_rate, journal_entry_id, source, notes,
                                     link_basis)
       VALUES (:u, :c, :i, :d, :amount, 'SEK', :rate, :je, 'setoff', :notes, :basis) RETURNING id""",
    u=caller,
    c=company_id,
    i=invoice_id,
    d=setoff_date,
    amount=invoice_applied,
    rate=invoice["exchange_rate"],
    je=entry_id,
    notes=f"Kvittning mot leverantörsfaktura {supplier_number}"[:500],
    basis=link_basis,
  )

  supplier_paid = _round2((supplier_invoice["paid_amount"] or _ZERO) + amount)
  supplier_left = max(_ZERO, _round2(supplier_remaining - amount))
  supplier_status = "paid" if supplier_left <= 0 else "partially_paid"
  await session.execute(
    text("""
      UPDATE supplier_invoices SET status = :status, paid_at = CASE WHEN :status = 'paid' THEN :paid_at ELSE paid_at END,
             paid_amount = :paid, remaining_amount = :left, payment_journal_entry_id = :je, updated_at = now()
       WHERE id = :id AND company_id = :c
    """),
    {
      "status": supplier_status,
      "paid_at": paid_at,
      "paid": supplier_paid,
      "left": supplier_left,
      "je": entry_id,
      "id": supplier_invoice_id,
      "c": company_id,
    },
  )
  supplier_payment_id = await _scalar(
    session,
    """INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, exchange_rate, journal_entry_id,
                                              notes, link_basis)
       VALUES (:u, :c, :i, :d, :amount, 'SEK', :rate, :je, :notes, :basis) RETURNING id""",
    u=caller,
    c=company_id,
    i=supplier_invoice_id,
    d=setoff_date,
    amount=amount,
    rate=supplier_invoice["exchange_rate"],
    je=entry_id,
    notes=f"Kvittning mot kundfaktura {invoice_number}"[:500],
    basis=link_basis,
  )

  await session.execute(
    text("""
      INSERT INTO counterparty_setoffs (id, company_id, user_id, party_id, invoice_id, supplier_invoice_id, amount, currency, setoff_date,
                                        journal_entry_id, invoice_payment_id, supplier_invoice_payment_id, note)
      VALUES (:id, :c, :u, CAST(CAST(:party AS text) AS uuid), :i, :si, :amount, 'SEK', :d, :je, :ip, :sip, :note)
    """),
    {
      "id": setoff_id,
      "c": company_id,
      "u": caller,
      "party": customer_party,
      "i": invoice_id,
      "si": supplier_invoice_id,
      "amount": amount,
      "d": setoff_date,
      "je": entry_id,
      "ip": invoice_payment_id,
      "sip": supplier_payment_id,
      "note": note,
    },
  )

  return {
    "ok": True,
    "setoff_id": str(setoff_id),
    "journal_entry_id": str(entry_id),
    "voucher_series": series,
    "voucher_number": committed["voucher_number"],
    "party_id": customer_party,
    "amount": amount,
    "ore_rounding": ore,
    "receivable_account": receivable,
    "payable_account": payable,
    "invoice": {
      "invoice_id": str(invoice_id),
      "payment_id": str(invoice_payment_id),
      "status": invoice_status,
      "paid_amount": invoice_paid,
      "remaining_amount": invoice_left,
    },
    "supplier_invoice": {
      "supplier_invoice_id": str(supplier_invoice_id),
      "payment_id": str(supplier_payment_id),
      "status": supplier_status,
      "paid_amount": supplier_paid,
      "remaining_amount": supplier_left,
    },
  }


def _ineligible(invoice: dict[str, Any], supplier_invoice: dict[str, Any]) -> dict[str, Any] | None:
  """The refusals the two locked rows decide on their own."""
  invoice_id, supplier_invoice_id = invoice["id"], supplier_invoice["id"]
  if (invoice["document_type"] or "invoice") != "invoice" or invoice["credited_invoice_id"] is not None:
    return _refused("SETOFF_INVOICE_NOT_ELIGIBLE", {"invoice_id": invoice_id, "document_type": invoice["document_type"]})
  if supplier_invoice["is_credit_note"]:
    return _refused("SETOFF_SUPPLIER_INVOICE_NOT_ELIGIBLE", {"supplier_invoice_id": supplier_invoice_id})
  if invoice["status"] not in _CUSTOMER_OPEN:
    return _refused("SETOFF_INVOICE_NOT_OPEN", {"invoice_id": invoice_id, "status": invoice["status"]})
  if supplier_invoice["status"] not in _SUPPLIER_OPEN:
    return _refused("SETOFF_SUPPLIER_INVOICE_NOT_OPEN", {"supplier_invoice_id": supplier_invoice_id, "status": supplier_invoice["status"]})
  currencies = (invoice["currency"], supplier_invoice["currency"])
  if any(currency not in (None, "SEK") for currency in currencies):
    return _refused("SETOFF_CURRENCY_UNSUPPORTED", {"invoice_currency": currencies[0], "supplier_invoice_currency": currencies[1]})
  if (invoice["deduction_total"] or _ZERO) > 0:
    return _refused("SETOFF_DEDUCTION_UNSUPPORTED", {"invoice_id": invoice_id})
  if invoice["journal_entry_id"] is None:
    return _refused("SETOFF_INVOICE_NOT_BOOKED", {"side": "customer", "invoice_id": invoice_id})
  if supplier_invoice["registration_journal_entry_id"] is None:
    return _refused("SETOFF_INVOICE_NOT_BOOKED", {"side": "supplier", "supplier_invoice_id": supplier_invoice_id})
  return None


async def reverse_counterparty_setoff(
  session: AsyncSession, company_id: UUID, setoff_id: UUID, storno_entry_id: UUID, user_id: UUID | None = None
) -> dict[str, Any]:
  """The RPC: gives both invoices the set-off amount back, removes the two payment rows and marks the set-off reversed.
  Refused unless `storno_entry_id` is the posted storno of the set-off's voucher."""
  async with session.begin_nested():
    return await _reverse(session, company_id, setoff_id, storno_entry_id, user_id)


async def _reverse(session: AsyncSession, company_id: UUID, setoff_id: UUID, storno_entry_id: UUID, user_id: UUID | None) -> dict[str, Any]:
  if await _writing_caller(session, company_id, user_id) is None:
    return _refused("SETOFF_FORBIDDEN")

  setoff = await _one(session, "SELECT * FROM counterparty_setoffs WHERE id = :id AND company_id = :c FOR UPDATE", id=setoff_id, c=company_id)
  if setoff is None:
    return _refused("SETOFF_NOT_FOUND")
  if setoff["status"] != "booked":
    return _refused("SETOFF_ALREADY_REVERSED")

  storno = await _one(
    session, "SELECT source_type, status, reverses_id FROM journal_entries WHERE id = :id AND company_id = :c", id=storno_entry_id, c=company_id
  )
  if storno is None or (storno["source_type"], storno["status"], storno["reverses_id"]) != ("storno", "posted", setoff["journal_entry_id"]):
    return _refused("SETOFF_STORNO_MISMATCH")

  # Same lock order as book_counterparty_setoff: the invoice first.
  invoice = await _one(session, "SELECT * FROM invoices WHERE id = :id AND company_id = :c FOR UPDATE", id=setoff["invoice_id"], c=company_id)
  if invoice is None:
    return _refused("SETOFF_REVERSAL_BLOCKED", {"reason": "invoice_missing"})
  supplier_invoice = await _one(
    session, "SELECT * FROM supplier_invoices WHERE id = :id AND company_id = :c FOR UPDATE", id=setoff["supplier_invoice_id"], c=company_id
  )
  if supplier_invoice is None:
    return _refused("SETOFF_REVERSAL_BLOCKED", {"reason": "supplier_invoice_missing"})
  # What the set-off cleared off the customer invoice: its payment row, an absorbed öresavrundning included.
  applied = await _scalar(session, "SELECT amount FROM invoice_payments WHERE id = :id AND company_id = :c", id=setoff["invoice_payment_id"], c=company_id)
  if applied is None:
    applied = setoff["amount"]

  invoice_paid_before = invoice["paid_amount"] or _ZERO
  supplier_paid_before = supplier_invoice["paid_amount"] or _ZERO
  if (
    invoice["status"] in ("written_off", "credited", "cancelled", "draft")
    or supplier_invoice["status"] in ("credited", "reversed")
    or invoice_paid_before < applied
    or supplier_paid_before < setoff["amount"]
  ):
    return _refused("SETOFF_REVERSAL_BLOCKED", {"invoice_status": invoice["status"], "supplier_invoice_status": supplier_invoice["status"]})

  today = await _today(session)

  def overdue(due_date: date | None) -> bool:
    return due_date is not None and due_date < today

  invoice_paid = _round2(invoice_paid_before - applied)
  invoice_remaining = _round2((invoice["remaining_amount"] or _ZERO) + applied)
  if invoice_paid > 0:
    invoice_status = "partially_paid"
  else:
    invoice_status = "overdue" if overdue(invoice["due_date"]) else "sent"
  await session.execute(
    text("""
      UPDATE invoices SET status = :status, paid_at = NULL, paid_amount = :paid, remaining_amount = :remaining, updated_at = now()
       WHERE id = :id AND company_id = :c
    """),
    {"status": invoice_status, "paid": invoice_paid, "remaining": invoice_remaining, "id": invoice["id"], "c": company_id},
  )

  supplier_paid = _round2(supplier_paid_before - setoff["amount"])
  supplier_remaining = _round2((supplier_invoice["remaining_amount"] or _ZERO) + setoff["amount"])
  if supplier_paid > 0:
    supplier_status = "partially_paid"
  elif overdue(supplier_invoice["due_date"]):
    supplier_status = "overdue"
  else:
    supplier_status = "approved" if supplier_invoice["approved_at"] is not None else "registered"
  await session.execute(
    text("""
      UPDATE supplier_invoices SET status = :status, paid_at = NULL, paid_amount = :paid, remaining_amount = :remaining,
             payment_journal_entry_id = CASE WHEN payment_journal_entry_id = :je THEN NULL ELSE payment_journal_entry_id END,
             updated_at = now()
       WHERE id = :id AND company_id = :c
    """),
    {
      "status": supplier_status,
      "paid": supplier_paid,
      "remaining": supplier_remaining,
      "je": setoff["journal_entry_id"],
      "id": supplier_invoice["id"],
      "c": company_id,
    },
  )

  await session.execute(text("DELETE FROM invoice_payments WHERE id = :id AND company_id = :c"), {"id": setoff["invoice_payment_id"], "c": company_id})
  await session.execute(
    text("DELETE FROM supplier_invoice_payments WHERE id = :id AND company_id = :c"), {"id": setoff["supplier_invoice_payment_id"], "c": company_id}
  )
  await session.execute(
    text("""
      UPDATE counterparty_setoffs SET status = 'reversed', reversed_at = now(), reversal_journal_entry_id = :storno
       WHERE id = :id AND company_id = :c
    """),
    {"storno": storno_entry_id, "id": setoff_id, "c": company_id},
  )

  return {
    "ok": True,
    "setoff_id": str(setoff_id),
    "invoice": {"invoice_id": str(invoice["id"]), "status": invoice_status, "paid_amount": invoice_paid, "remaining_amount": invoice_remaining},
    "supplier_invoice": {
      "supplier_invoice_id": str(supplier_invoice["id"]),
      "status": supplier_status,
      "paid_amount": supplier_paid,
      "remaining_amount": supplier_remaining,
    },
  }
