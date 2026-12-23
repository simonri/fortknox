"""Port of the `match_batch_allocate(p_tx_id, p_allocations, p_company_id, p_user_id, p_actor_type, p_actor_label,
p_fee_lines, p_cash_lines, p_debt_lines, p_event_ids, p_event_mode)` RPC (db_objects: reconciliation, python_service;
SECURITY DEFINER), from its body at the f55bc8614 pin (20261127121500_whole_krona_remainder_reads_booked_ore).

One SEK bank transaction is booked against N customer invoices OR N supplier invoices as one verifikat:
- per allocation a 1510 credit / 2440 debit. A foreign invoice clears what the ledger carries (document_clearing_sek)
  with the FX difference on 3960/7960; a sub-krona difference settles a SEK invoice in full with the residual on 3740
  (#1717), less the öresavrundning the invoice's own verifikat already booked (20261119090000);
- or, under kontantmetoden, the revenue, moms and öre lines of unbooked customer invoices paid in full (`cash_lines`,
  20261031100700), every allocation or none: source_type invoice_cash_payment;
- a payment service's fee rows (issue #131), then the rows from before (`debt_lines`: a 244x debt or 151x receivable
  that only the import knows, 20261120150000 and 20261124100000);
- one bank leg on capture_bank_booking_context's settlement account.
Each invoice advances (paid_amount, remaining_amount, status, paid_at at UTC noon of the bank date) and gets its payment
row; the transaction points at the verifikat. The payment rows and the transaction record their link basis.

Every refusal returns `{ok: False, code, details?}` before anything is written, in the SQL's order. The function runs
in one savepoint, so an exception part-way (a refused commit, a malformed id or amount the SQL's casts refused) rolls
back everything it wrote, as the plpgsql function did.

Writes: the verifikat goes through api.bookkeeping.engine (PLAN 4.3, as banking's bulk_book_transactions does):
create_draft_entry with the resolved series, the period and the captured bank_booking_context, then commit_entry. The
SQL inserted the draft and its lines itself and called commit_journal_entry; the differences are recorded in
DECISIONS.md (reconciliation.tests.01).

Actor: Accounted honoured p_user_id only for the service role and otherwise took auth.uid(). Here a session with a
signed-in user (app.user_id) is that user and `user_id` is ignored; a backend session (no user, actor_type system or
cron: workers, the pending-operations commit) is the service role and takes `user_id`; a session with no context at
all is the caller with no JWT, refused like one. p_actor_type / p_actor_label are the commit actor (run_with_actor), which
commit_entry stamps and the link basis reads.

Numeric math is Postgres numeric: ROUND(x * 100) / 100 rounds half away from zero (Decimal ROUND_HALF_UP).
"""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.ore_rounding import ore_settlement_residual
from api.common.business_event_links import link_business_events_to_draft
from api.common.db.context import current_db_context
from api.common.link_basis import door_link_basis, resolve_link_basis
from api.dimensions.service import coerce_dimensions_bag
from api.documents.carried_sek import document_carried_sek
from api.reconciliation.db import plain_value
from api.transactions import bank_booking_state

_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)
_MILLION = Decimal(1_000_000)
_HALF_ORE = Decimal("0.005")
_FX_BAND = Decimal("0.10")
_FX_RATE_CEILING = Decimal(100000)

_CUSTOMER_OPEN = ("sent", "overdue", "partially_paid")
_SUPPLIER_OPEN = ("registered", "approved", "overdue", "partially_paid")
_BACKEND_ACTORS = ("system", "cron")

_MAX_EXTRA_ROWS = 5
_MAX_CASH_LINES = 50
_FEE_ACCOUNT = re.compile(r"6[0-9]{3}")
_CASH_LINE_ACCOUNT = re.compile(r"[0-9]{4}")
_DEBT_ACCOUNT = re.compile(r"244[0-9]")
_RECEIVABLE_ACCOUNT = re.compile(r"151[0-9]")


@dataclass(frozen=True, slots=True)
class _Extras:
  """The optional parameters of the RPC, as given."""

  fee_lines: Any
  cash_lines: Any
  debt_lines: Any
  event_ids: Iterable[UUID | str | None] | None
  event_mode: str | None


def _round2(value: Decimal) -> Decimal:
  """`ROUND(x * 100) / 100` on numeric."""
  return (value * _HUNDRED).quantize(_ONE, rounding=ROUND_HALF_UP) / _HUNDRED


def _round6(value: Decimal) -> Decimal:
  """`ROUND(x * 1000000) / 1000000` on numeric."""
  return (value * _MILLION).quantize(_ONE, rounding=ROUND_HALF_UP) / _MILLION


def _str(value: Any) -> str | None:
  return None if value is None else str(value)


def _refused(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  out: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    out["details"] = details
  return out


async def _caller(session: AsyncSession, user_id: UUID | str | None) -> str | None:
  ctx = current_db_context(session)
  if ctx is not None and ctx.user_id is not None:
    return str(ctx.user_id)
  if ctx is not None and ctx.actor_type in _BACKEND_ACTORS:
    return _str(user_id)
  return None


async def _ordered_allocations(session: AsyncSession, allocations: Any) -> tuple[str | None, list[dict[str, Any]]]:
  """jsonb_typeof(p_allocations) and the elements as the SQL's loops walked them (ORDER BY COALESCE(invoice_id,
  supplier_invoice_id, '')), each with the `->>` text of kind, amount, invoice_id and supplier_invoice_id and the
  element's own `->0`-style position."""
  payload = json.dumps(allocations, default=str)
  kind = (await session.execute(text("SELECT jsonb_typeof(CAST(:a AS jsonb))"), {"a": payload})).scalar_one()
  if kind != "array":
    return kind, []
  found = (
    (
      await session.execute(
        text("""
          SELECT t.ord, t.value->>'kind' AS kind, t.value->>'amount' AS amount, t.value->>'invoice_id' AS invoice_id,
                 t.value->>'supplier_invoice_id' AS supplier_invoice_id
            FROM jsonb_array_elements(CAST(:a AS jsonb)) WITH ORDINALITY AS t(value, ord)
           ORDER BY COALESCE(t.value->>'invoice_id', t.value->>'supplier_invoice_id', '')
        """),
        {"a": payload},
      )
    )
    .mappings()
    .all()
  )
  return kind, [dict(row) for row in found]


async def _numeric(session: AsyncSession, raw: str | None) -> Decimal | None:
  """`(v_allocation->>'amount')::numeric`: Postgres' own cast, so a malformed amount raises as the SQL did."""
  if raw is None:
    return None
  return (await session.execute(text("SELECT CAST(:t AS numeric)"), {"t": raw})).scalar_one()


async def _uuid(session: AsyncSession, raw: str | None) -> str | None:
  """`(... ->> 'invoice_id')::uuid`: Postgres' cast (a malformed id raises), as text."""
  if raw is None:
    return None
  return str((await session.execute(text("SELECT CAST(:t AS uuid)"), {"t": raw})).scalar_one())


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  row = (await session.execute(text(sql), params)).mappings().first()
  return dict(row) if row is not None else None


def _fx_deviation_too_large(sek: Decimal, booked_sek: Decimal) -> bool:
  """The SQL helper fx_deviation_too_large(p_sek, p_booked_sek), on numeric."""
  return abs(sek - booked_sek) > abs(booked_sek) * _FX_BAND


async def _clearing_sek(session: AsyncSession, company: str, side: str, document_id: str, remaining: Decimal, rate: Decimal) -> Decimal:
  """The SQL helper document_clearing_sek: what the ledger carries for a foreign document, else its remainder at its own
  rate."""
  carried = await document_carried_sek(session, UUID(company), side, UUID(document_id))
  return carried["sek"] if carried["ok"] else _round2(remaining * rate)


async def _amount_refusal(
  session: AsyncSession, company: str, side: str, index: int, target: str, amount: Decimal, remaining: Decimal, currency: str, rate: Decimal | None
) -> dict[str, Any] | None:
  """The per-invoice amount checks the validation loop runs for both kinds (the same SQL on each side)."""
  ref = {"index": index, "invoice_id" if side == "customer" else "supplier_invoice_id": target}
  if currency == "SEK":
    # #1717: a sub-krona overshoot is öresavrundning, absorbed into 3740 below; >= 1.00 kr is a real overpayment.
    if _round2(amount - remaining) > 0 and ore_settlement_residual(remaining, amount) == 0:
      return _refused("BATCH_OVERSHOOT", {**ref, "requested": amount, "remaining": remaining})
    return None
  if rate is None or rate <= 0 or rate >= _FX_RATE_CEILING:
    return _refused("BATCH_FX_RATE_MISSING", {**ref, "invoice_currency": currency})
  booked_sek = await _clearing_sek(session, company, side, target, remaining, rate)
  if _fx_deviation_too_large(amount, booked_sek):
    return _refused("BATCH_FX_DEVIATION_TOO_LARGE", {**ref, "allocation_amount": amount, "expected_sek": booked_sek})
  return None


def _json_number(raw: Any) -> Decimal | None:
  """A JSON number (jsonb_typeof 'number') as numeric; None for anything else."""
  if isinstance(raw, bool) or not isinstance(raw, int | float | Decimal):
    return None
  value = Decimal(str(raw))
  return value if value.is_finite() else None


async def _active_account(session: AsyncSession, company: str, account: str | None, pattern: re.Pattern[str]) -> bool:
  if account is None or not pattern.fullmatch(account):
    return False
  found = await _one(
    session,
    "SELECT 1 AS one FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = :a AND is_active",
    {"c": company, "a": account},
  )
  return found is not None


async def _cash_line_rows(
  session: AsyncSession, company: str, index: int, invoice: dict[str, Any], amount: Decimal, accounting_method: str | None, given: Any
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
  """Kontantmetoden (20261031100700): one unbooked customer invoice's part of the verifikat, the single cash match's entry
  without its bank leg. Only for an unbooked SEK invoice of a kontantmetoden company with nothing paid before, settled in
  full (inside the öre band); each line one side in whole öre on an active account, the lines crediting net exactly the
  allocation."""
  ref = {"index": index, "invoice_id": str(invoice["id"])}

  def invalid(reason: str, **details: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return [], _refused("BATCH_CASH_LINES_INVALID", {**ref, **details, "reason": reason})

  remaining = invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"]
  if (
    accounting_method != "cash"
    or invoice["journal_entry_id"] is not None
    or _round2(invoice["paid_amount"] or _ZERO) != 0
    or (invoice["currency"] or "SEK") != "SEK"
    or (_round2(remaining - amount) != 0 and ore_settlement_residual(remaining, amount) == 0)
  ):
    return invalid("not_an_unbooked_cash_invoice_paid_in_full")
  if not isinstance(given, list | tuple) or not 0 < len(given) <= _MAX_CASH_LINES:
    return invalid("lines")

  lines: list[dict[str, Any]] = []
  net = _ZERO
  for number, item in enumerate(given):
    debit = _json_number(item.get("debit_amount")) if isinstance(item, dict) else None
    credit = _json_number(item.get("credit_amount")) if isinstance(item, dict) else None
    if debit is None or credit is None:
      return invalid("line", line=number)
    if debit < 0 or credit < 0 or debit != _round2(debit) or credit != _round2(credit) or (debit > 0) == (credit > 0):
      return invalid("amount", line=number)
    account = _str(item.get("account_number"))
    if not await _active_account(session, company, account, _CASH_LINE_ACCOUNT):
      return invalid("account", line=number, account=account)
    net += credit - debit
    lines.append(
      {
        "account": account,
        "debit": debit,
        "credit": credit,
        "description": (_str(item.get("line_description")) or "").strip(" "),
        "dimensions": item.get("dimensions"),
      }
    )
  if abs(net - amount) >= _HALF_ORE:
    return invalid("unbalanced", lines_net=net, amount=amount)
  return lines, None


async def _fee_rows(session: AsyncSession, company: str, fee_lines: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
  """The fee rows (20261028231700): at most five, each a debit on an active class 6 cost account of the company's chart in
  whole öre. An exempt payment service (ML 10 kap. 33 §): no VAT line, and no momsdeklaration ruta reads class 6."""
  if fee_lines is None:
    return [], None
  if not isinstance(fee_lines, list | tuple) or len(fee_lines) > _MAX_EXTRA_ROWS:
    return [], _refused("BATCH_FEE_INVALID", {"reason": "at_most_five_rows"})
  fees: list[dict[str, Any]] = []
  for index, fee in enumerate(fee_lines):
    amount = _json_number(fee.get("amount")) if isinstance(fee, dict) else None
    if amount is None:
      return [], _refused("BATCH_FEE_INVALID", {"index": index})
    if amount <= 0 or amount != _round2(amount):
      return [], _refused("BATCH_FEE_INVALID", {"index": index, "amount": amount})
    account = _str(fee.get("account"))
    if not await _active_account(session, company, account, _FEE_ACCOUNT):
      return [], _refused("BATCH_FEE_ACCOUNT_INVALID", {"index": index, "account": account})
    fees.append({"account": account, "amount": amount, "description": ((_str(fee.get("description")) or "").strip(" ") or "Avgift betaltjänst")[:100]})
  return fees, None


async def _debt_rows(
  session: AsyncSession, company: str, debt_lines: Any, *, customer: bool, fee_count: int
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
  """The rows from before (20261120150000, 20261124100000): an invoice the row also pays that was registered or issued
  before the company kept its books here. A supplier batch debits an active 244x account, a customer batch credits an
  active 151x one, in whole öre; at most five, fee rows included. No VAT line: the moms was booked with the invoice."""
  if debt_lines is None:
    return [], None
  code = "BATCH_RECEIVABLE" if customer else "BATCH_DEBT"
  pattern = _RECEIVABLE_ACCOUNT if customer else _DEBT_ACCOUNT
  default_text = "Kundfordran från tidigare bokföring" if customer else "Leverantörsskuld från tidigare bokföring"
  if not isinstance(debt_lines, list | tuple) or len(debt_lines) > _MAX_EXTRA_ROWS:
    return [], _refused(f"{code}_INVALID", {"reason": "at_most_five_rows"})
  if fee_count + len(debt_lines) > _MAX_EXTRA_ROWS:
    return [], _refused(f"{code}_INVALID", {"reason": "at_most_five_extra_rows", "fees": fee_count, "debts": len(debt_lines)})
  debts: list[dict[str, Any]] = []
  for index, debt in enumerate(debt_lines):
    amount = _json_number(debt.get("amount")) if isinstance(debt, dict) else None
    if amount is None:
      return [], _refused(f"{code}_INVALID", {"index": index})
    if amount <= 0 or amount != _round2(amount):
      return [], _refused(f"{code}_INVALID", {"index": index, "amount": amount})
    account = _str(debt.get("account"))
    if not await _active_account(session, company, account, pattern):
      return [], _refused(f"{code}_ACCOUNT_INVALID", {"index": index, "account": account})
    debts.append({"account": account, "amount": amount, "description": ((_str(debt.get("description")) or "").strip(" ") or default_text)[:100]})
  return debts, None


def _has_ore(value: Decimal | None) -> bool:
  rounded = _round2(value if value is not None else _ZERO)
  return rounded != rounded.to_integral_value()


async def _booked_ore(session: AsyncSession, company: str, invoice_id: str, doc: dict[str, Any], remaining: Decimal, amount: Decimal) -> Decimal:
  """The öresavrundning a SEK customer invoice's own verifikat already booked (bookedOreRounding, 20261119090000): the
  remainder less what 1510 carries, inside the öre band, else 0. Read only on a settlement in full of a booked invoice
  with öre in its remainder or its total (hasOreToRound, 20261127121500), so the rounding is not booked twice."""
  settles = ore_settlement_residual(remaining, amount) != 0 or _round2(amount) == _round2(remaining)
  if not settles or doc["journal_entry_id"] is None or _round2(remaining) <= _HALF_ORE:
    return _ZERO
  if not _has_ore(remaining) and not _has_ore(doc["total"]):
    return _ZERO
  carried = await document_carried_sek(session, UUID(company), "customer", UUID(invoice_id))
  return ore_settlement_residual(remaining, carried["sek"]) if carried["ok"] else _ZERO


async def _link_basis(session: AsyncSession) -> str | None:
  """resolve_link_basis('user_confirmed', p_actor_type): the commit actor, else the session's actor setting. A system
  session with no user only marks the service door (_caller), which carried no actor setting in Accounted."""
  actor = get_actor()
  ctx = current_db_context(session)
  if actor is None and ctx is not None and ctx.user_id is None and ctx.actor_type == "system":
    return door_link_basis("user_confirmed", None)
  return await resolve_link_basis(session, "user_confirmed", actor.type if actor is not None else None)


async def match_batch_allocate(
  session: AsyncSession,
  transaction_id: UUID | str,
  allocations: Any,
  company_id: UUID | str,
  user_id: UUID | str | None = None,
  *,
  fee_lines: Any = None,
  cash_lines: Any = None,
  debt_lines: Any = None,
  event_ids: Iterable[UUID | str | None] | None = None,
  event_mode: str | None = None,
) -> dict[str, Any]:
  """The RPC. `allocations` items are {kind: 'customer_invoice', invoice_id, amount} or {kind: 'supplier_invoice',
  supplier_invoice_id, amount}. Returns {ok: True, journal_entry_id, voucher_series, voucher_number, tx_id,
  allocations: [{kind, invoice_id | supplier_invoice_id, payment_id, status, paid_amount, remaining_amount, amount,
  cross_currency}], total_allocated, total_fees, total_debts, cash_method, leftover: 0} or {ok: False, code, details?}.

  `fee_lines` and `debt_lines`: [{account, amount, description?}]. `cash_lines`: {invoice id: [{account_number,
  debit_amount, credit_amount, line_description?, dimensions?}]}. `event_ids`: the posting port's business events, one per
  allocation, linked to the draft before its number is drawn (`event_mode` strict: a refused link fails the booking)."""
  async with session.begin_nested():
    return await _match_batch_allocate(
      session, str(transaction_id), allocations, str(company_id), user_id, _Extras(fee_lines, cash_lines, debt_lines, event_ids, event_mode)
    )


async def _match_batch_allocate(
  session: AsyncSession, tx_id: str, allocations: Any, company: str, user_id: UUID | str | None, extras: _Extras
) -> dict[str, Any]:
  caller = await _caller(session, user_id)
  if caller is None:
    return _refused("BATCH_UNAUTHORIZED")
  member = await _one(
    session, "SELECT 1 AS one FROM company_members WHERE user_id = CAST(:u AS uuid) AND company_id = CAST(:c AS uuid)", {"u": caller, "c": company}
  )
  if member is None:
    return _refused("BATCH_UNAUTHORIZED")

  await bank_booking_state.lock_cash_account_booking_state(session, company)

  tx = await _one(session, "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE", {"id": tx_id, "c": company})
  if tx is None:
    return _refused("BATCH_TX_NOT_FOUND")
  # The row as decideBankRowRebooking reads it (20261101023500): the pointer and the bank_line links to a posted verifikat
  # book it, a pointer at one no longer posted does not, and an ignored row can carry no verifikat.
  if tx["is_ignored"]:
    return _refused("BANK_ROW_IGNORED")
  booked_by = (
    await session.execute(
      text("SELECT public.bank_row_posted_anchor(CAST(:c AS uuid), CAST(:id AS uuid), CAST(:pointer AS uuid))"),
      {"c": company, "id": tx_id, "pointer": _str(tx["journal_entry_id"])},
    )
  ).scalar_one()
  if booked_by is not None:
    return _refused("BATCH_TX_ALREADY_BOOKED", {"journal_entry_id": str(booked_by)})
  # The debit and credit columns are kronor, and nothing here can read a foreign row in them (20261101120200).
  if (tx["currency"] if tx["currency"] is not None else "SEK").upper() != "SEK":
    return _refused("BATCH_FOREIGN_CURRENCY", {"currency": tx["currency"]})
  if tx["amount"] == 0:
    return _refused("BATCH_TX_ZERO_AMOUNT")
  tx_amount: Decimal = tx["amount"]
  tx_abs = abs(tx_amount)
  tx_date: date = tx["date"]
  tx_date_short = tx_date.isoformat()[:10]

  array_kind, ordered = await _ordered_allocations(session, allocations)
  if array_kind != "array" or not ordered:
    return _refused("BATCH_NO_ALLOCATIONS")

  if extras.cash_lines is not None and not isinstance(extras.cash_lines, dict):
    return _refused("BATCH_CASH_LINES_INVALID", {"reason": "not_an_object"})
  cash_given: dict[str, Any] = {str(k): v for k, v in (extras.cash_lines or {}).items()}
  cash_rows: dict[str, list[dict[str, Any]]] = {}
  accounting_method = (
    await session.execute(text("SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": company})
  ).scalar_one_or_none()

  total_allocated = _ZERO
  has_customer = False
  has_supplier = False
  seen_ids: list[str] = []
  for index, alloc in enumerate(ordered):
    kind = alloc["kind"]
    amount = await _numeric(session, alloc["amount"])
    target_id = alloc["invoice_id"] if alloc["invoice_id"] is not None else alloc["supplier_invoice_id"]

    if amount is None or amount <= 0:
      return _refused("BATCH_INVALID_AMOUNT", {"index": index, "amount": amount})
    if target_id is not None and target_id in seen_ids:
      return _refused("BATCH_DUPLICATE_ALLOCATION", {"id": target_id, "index": index})
    if target_id is not None:
      seen_ids.append(target_id)
    total_allocated += amount

    if kind == "customer_invoice":
      has_customer = True
      invoice_id = await _uuid(session, alloc["invoice_id"])
      invoice = (
        await _one(
          session, "SELECT * FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE", {"id": invoice_id, "c": company}
        )
        if invoice_id is not None
        else None
      )
      if invoice is None:
        return _refused("BATCH_INVOICE_NOT_FOUND", {"index": index, "invoice_id": invoice_id})
      if invoice["status"] not in _CUSTOMER_OPEN:
        return _refused("BATCH_INVOICE_NOT_OPEN", {"index": index, "invoice_id": invoice_id, "status": invoice["status"]})
      if cash_given.get(invoice_id) is not None:
        cash_rows[invoice_id], refusal = await _cash_line_rows(session, company, index, invoice, amount, accounting_method, cash_given[invoice_id])
        if refusal is not None:
          return refusal
      elif accounting_method == "cash" and invoice["journal_entry_id"] is None:
        # No verifikat, so no 1510 to clear: the sale is booked at payment, from cash_lines.
        return _refused("BATCH_CASH_METHOD_UNBOOKED_INVOICE", {"index": index, "invoice_id": invoice_id})
      remaining = invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"]
      refusal = await _amount_refusal(
        session, company, "customer", index, invoice_id, amount, remaining, invoice["currency"] or "SEK", invoice["exchange_rate"]
      )
      if refusal is not None:
        return refusal
    elif kind == "supplier_invoice":
      has_supplier = True
      supplier_invoice_id = await _uuid(session, alloc["supplier_invoice_id"])
      si = (
        await _one(
          session,
          "SELECT * FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE",
          {"id": supplier_invoice_id, "c": company},
        )
        if supplier_invoice_id is not None
        else None
      )
      if si is None:
        return _refused("BATCH_SUPPLIER_INVOICE_NOT_FOUND", {"index": index, "supplier_invoice_id": supplier_invoice_id})
      if si["status"] not in _SUPPLIER_OPEN:
        return _refused("BATCH_SUPPLIER_INVOICE_NOT_OPEN", {"index": index, "supplier_invoice_id": supplier_invoice_id, "status": si["status"]})
      remaining = si["remaining_amount"] if si["remaining_amount"] is not None else si["total"]
      refusal = await _amount_refusal(session, company, "supplier", index, supplier_invoice_id, amount, remaining, si["currency"], si["exchange_rate"])
      if refusal is not None:
        return refusal
    else:
      return _refused("BATCH_INVALID_KIND", {"index": index, "kind": kind})

  if has_customer and has_supplier:
    return _refused("BATCH_MIXED_KINDS_UNSUPPORTED")

  # One verifikat, one source type: every allocation books from cash_lines or none does, and every key names one of them.
  if cash_given and (has_supplier or len(cash_rows) != len(ordered) or len(cash_rows) != len(cash_given)):
    return _refused("BATCH_CASH_LINES_MIXED", {"cash_allocations": len(cash_rows), "allocations": len(ordered)})

  fees, refusal = await _fee_rows(session, company, extras.fee_lines)
  if refusal is not None:
    return refusal
  total_fees = sum((fee["amount"] for fee in fees), _ZERO)
  if fees and total_fees >= total_allocated:
    return _refused("BATCH_FEE_TOO_LARGE", {"fees": total_fees, "allocated": total_allocated})
  debts, refusal = await _debt_rows(session, company, extras.debt_lines, customer=has_customer, fee_count=len(fees))
  if refusal is not None:
    return refusal
  total_debts = sum((debt["amount"] for debt in debts), _ZERO)
  # A payout is the invoices less the fees the provider withheld; a payment is the invoices plus the fees the bank charged
  # on top. Either also carries its rows from before.
  net_settled = (total_allocated - total_fees if has_customer else total_allocated + total_fees) + total_debts

  sums = {"allocated": total_allocated, "fees": total_fees, "debts": total_debts, "tx_amount_abs": tx_abs}
  if net_settled > tx_abs + _HALF_ORE:
    return _refused("BATCH_AMOUNT_EXCEEDS_TX", sums)
  if net_settled < tx_abs - _HALF_ORE:
    return _refused("BATCH_AMOUNT_BELOW_TX", sums)

  if has_customer and tx_amount <= 0:
    return _refused("BATCH_DIRECTION_MISMATCH", {"expected": "income", "tx_amount": tx_amount})
  if has_supplier and tx_amount >= 0:
    return _refused("BATCH_DIRECTION_MISMATCH", {"expected": "expense", "tx_amount": tx_amount})

  period = await _one(
    session,
    """
      SELECT id, is_closed, locked_at FROM fiscal_periods
       WHERE company_id = CAST(:c AS uuid) AND CAST(:d AS date) BETWEEN period_start AND period_end
       ORDER BY period_start DESC LIMIT 1
    """,
    {"c": company, "d": tx_date},
  )
  if period is None:
    return _refused("BATCH_NO_FISCAL_PERIOD", {"tx_date": tx_date_short})
  if period["is_closed"] or period["locked_at"] is not None:
    return _refused(
      "BATCH_PERIOD_LOCKED",
      {
        "fiscal_period_id": str(period["id"]),
        "is_closed": period["is_closed"],
        "locked_at": plain_value(period["locked_at"]),
      },
    )

  # One invoice: the header names it as the single-invoice match routes do (the displayed customer number, the
  # external one for a self-billed invoice), the name part left off when there is none. Two or more, or a
  # row from before beside it: samling.
  if len(ordered) == 1 and not debts:
    if has_customer:
      named = await _one(
        session,
        """
          SELECT COALESCE(i.invoice_number, i.external_invoice_number) AS number, c.name
            FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
           WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)
        """,
        {"id": ordered[0]["invoice_id"], "c": company},
      )
      description = "Inbetalning kundfaktura"
    else:
      named = await _one(
        session,
        """
          SELECT si.supplier_invoice_number AS number, s.name
            FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
           WHERE si.id = CAST(:id AS uuid) AND si.company_id = CAST(:c AS uuid)
        """,
        {"id": ordered[0]["supplier_invoice_id"], "c": company},
      )
      description = "Utbetalning leverantörsfaktura"
    number = named["number"] if named else None
    name = named["name"] if named else None
    if number:
      description += f" {number}"
    if name:
      description += f", {name}"
  else:
    description = f"Samlingsinbetalning {tx_date_short}" if has_customer else f"Samlingsbetalning {tx_date_short}"
  # invoice_cash_payment is what the single cash match books: the kontantmetod cut-off and the ROT/RUT payout read it.
  source_type = "invoice_cash_payment" if cash_rows else "invoice_paid" if has_customer else "supplier_invoice_paid"

  # The company's series for this source_type when it is a single A-Z letter, else A (resolveDefaultSeriesForSource).
  series_raw = (
    await session.execute(
      text("SELECT cs.default_voucher_series_per_source_type ->> :st FROM company_settings cs WHERE cs.company_id = CAST(:c AS uuid)"),
      {"st": source_type, "c": company},
    )
  ).scalar_one_or_none()
  voucher_series = series_raw if isinstance(series_raw, str) and len(series_raw) == 1 and "A" <= series_raw <= "Z" else "A"

  bank_context = await bank_booking_state.capture_bank_booking_context(session, company, [tx_id])
  bank_account = bank_context[0]["settlement_account"] if bank_context else None

  lines: list[dict[str, Any]] = []

  def line(account: Any, debit: Decimal, credit: Decimal, line_description: str | None, dims: dict[str, str]) -> None:
    lines.append(
      {
        "account_number": account,
        "debit_amount": debit,
        "credit_amount": credit,
        "currency": "SEK",
        "line_description": line_description,
        "dimensions": dims,
      }
    )

  bank_dims: dict[str, str] = {}
  for index, alloc in enumerate(ordered):
    amount = await _numeric(session, alloc["amount"])
    assert amount is not None  # refused above otherwise
    if has_customer:
      doc = await _one(
        session,
        """
          SELECT invoice_number AS number, NULL AS supplier_name, currency, exchange_rate, remaining_amount, total, default_dimensions,
                 journal_entry_id
            FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
        """,
        {"id": await _uuid(session, alloc["invoice_id"]), "c": company},
      )
    else:
      doc = await _one(
        session,
        """
          SELECT si.supplier_invoice_number AS number, s.name AS supplier_name, si.currency, si.exchange_rate, si.remaining_amount,
                 si.total, si.default_dimensions
            FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
           WHERE si.id = CAST(:id AS uuid) AND si.company_id = CAST(:c AS uuid)
        """,
        {"id": await _uuid(session, alloc["supplier_invoice_id"]), "c": company},
      )
    assert doc is not None  # locked FOR UPDATE above
    doc_dims = coerce_dimensions_bag(doc["default_dimensions"]) or {}
    remaining = doc["remaining_amount"] if doc["remaining_amount"] is not None else doc["total"]
    number_short = (doc["number"] or "")[:32]
    currency = doc["currency"] or "SEK"
    rate = doc["exchange_rate"]

    if has_customer:
      invoice_id = await _uuid(session, alloc["invoice_id"])
      assert invoice_id is not None
      if cash_rows:
        for row in cash_rows[invoice_id]:
          dims = coerce_dimensions_bag(row["dimensions"]) or {} if isinstance(row["dimensions"], dict) else doc_dims
          line(row["account"], row["debit"], row["credit"], (row["description"] or f"Faktura {number_short}")[:200], dims)
      elif currency == "SEK":
        # #1717: inside the öre band clear the FULL remaining off 1510 and let 3740 carry the residual. Short-paid is
        # Dr 3740 (förlust), over-paid Cr 3740 (vinst). Öre the invoice's own verifikat rounded are not on 1510.
        ore_diff = ore_settlement_residual(remaining, amount)
        booked_ore = await _booked_ore(session, company, invoice_id, doc, remaining, amount)
        if ore_diff != 0 or booked_ore != 0:
          line("1510", _ZERO, _round2(remaining) - booked_ore, f"Faktura {number_short}", doc_dims)
          ore_left = ore_diff - booked_ore
          if ore_left > 0:
            line("3740", ore_left, _ZERO, "Öresavrundning", doc_dims)
          elif ore_left < 0:
            line("3740", _ZERO, abs(ore_left), "Öresavrundning", doc_dims)
        else:
          line("1510", _ZERO, amount, f"Faktura {number_short}", doc_dims)
      else:
        booked_sek = await _clearing_sek(session, company, "customer", invoice_id, remaining, rate)
        fx_diff = _round2(booked_sek - amount)
        line("1510", _ZERO, booked_sek, f"Faktura {number_short} ({currency})", doc_dims)
        if abs(fx_diff) > _HALF_ORE:
          if fx_diff > 0:
            line("7960", fx_diff, _ZERO, f"Valutakursförlust {number_short}", doc_dims)
          else:
            line("3960", _ZERO, abs(fx_diff), f"Valutakursvinst {number_short}", doc_dims)
    else:
      supplier_text = f"{doc['supplier_name'] or ''} - {number_short}"
      if currency == "SEK":
        # #1717, supplier mirror: paid less than owed is Cr 3740 (vinst), more Dr 3740 (förlust).
        ore_diff = ore_settlement_residual(remaining, amount)
        if ore_diff != 0:
          line("2440", _round2(remaining), _ZERO, supplier_text.strip(" -"), doc_dims)
          if ore_diff > 0:
            line("3740", _ZERO, ore_diff, "Öresavrundning", doc_dims)
          else:
            line("3740", abs(ore_diff), _ZERO, "Öresavrundning", doc_dims)
        else:
          line("2440", amount, _ZERO, supplier_text.strip(" -"), doc_dims)
      else:
        supplier_invoice_id = await _uuid(session, alloc["supplier_invoice_id"])
        assert supplier_invoice_id is not None
        booked_sek = await _clearing_sek(session, company, "supplier", supplier_invoice_id, remaining, rate)
        fx_diff = _round2(booked_sek - amount)
        line("2440", booked_sek, _ZERO, f"{supplier_text} ({currency})".strip(" -"), doc_dims)
        if abs(fx_diff) > _HALF_ORE:
          if fx_diff > 0:
            line("3960", _ZERO, fx_diff, f"Valutakursvinst {number_short}", doc_dims)
          else:
            line("7960", abs(fx_diff), _ZERO, f"Valutakursförlust {number_short}", doc_dims)
    # The bank leg settles every allocation at once: it carries a bag only when every document carries the same one.
    if index == 0:
      bank_dims = doc_dims
    elif bank_dims != doc_dims:
      bank_dims = {}

  # A debit on both sides (withheld from a payout, or added to a payment). A fee belongs to the row as a whole, so it
  # carries the bank leg's bag.
  for fee in fees:
    line(fee["account"], fee["amount"], _ZERO, fee["description"], bank_dims)

  # A row from before belongs to none of the settled documents, so it carries no dimensions.
  for debt in debts:
    line(debt["account"], _ZERO if has_customer else debt["amount"], debt["amount"] if has_customer else _ZERO, debt["description"], {})

  if has_customer:
    line(bank_account, tx_abs, _ZERO, f"Inbetalning {tx_date_short}", bank_dims)
  else:
    line(bank_account, _ZERO, tx_abs, f"Utbetalning {tx_date_short}", bank_dims)

  period_id = str(period["id"])
  draft = await engine.create_draft_entry(
    session,
    company,
    caller,
    {
      "fiscal_period_id": period_id,
      "entry_date": tx_date_short,
      "description": description,
      "source_type": source_type,
      "voucher_series": voucher_series,
      "bank_booking_context": bank_context,
      "lines": lines,
    },
    # The RPC never ran the registry validation of a bag: it copies the documents' stored bags (coerced).
    replay_dimensions=True,
  )
  journal_entry_id = str(draft["id"])
  await link_business_events_to_draft(session, company, journal_entry_id, extras.event_ids, "produced", extras.event_mode)
  committed = await engine.commit_entry(session, company, caller, journal_entry_id, function_commit=True)
  voucher_number = committed["voucher_number"]

  paid_at = datetime.combine(tx_date, time(12), tzinfo=UTC)
  link_basis = await _link_basis(session)
  results: list[dict[str, Any]] = []
  for alloc in ordered:
    amount = await _numeric(session, alloc["amount"])
    assert amount is not None
    if has_customer:
      invoice_id = await _uuid(session, alloc["invoice_id"])
      doc = await _one(session, "SELECT * FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": invoice_id, "c": company})
    else:
      invoice_id = await _uuid(session, alloc["supplier_invoice_id"])
      doc = await _one(
        session, "SELECT * FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": invoice_id, "c": company}
      )
    assert doc is not None
    open_amount = doc["remaining_amount"] if doc["remaining_amount"] is not None else doc["total"]

    payment_rate: Decimal | None
    cross_currency = (doc["currency"] or "SEK") != "SEK"
    if not cross_currency:
      # #1717: inside the öre band the payment records the FULL remaining, so the invoice lands on 0 and 'paid'.
      remaining = _round2(open_amount)
      paid_in_invoice_currency = remaining if ore_settlement_residual(remaining, amount) != 0 else amount
      payment_rate = None
    else:
      paid_in_invoice_currency = open_amount
      # The effective payment-day rate, SEK paid / foreign remaining.
      payment_rate = _round6(amount / paid_in_invoice_currency) if paid_in_invoice_currency > 0 else None

    new_paid = _round2((doc["paid_amount"] if doc["paid_amount"] is not None else _ZERO) + paid_in_invoice_currency)
    new_remaining = max(_ZERO, _round2(open_amount - paid_in_invoice_currency))
    new_status = "paid" if new_remaining <= _HALF_ORE else "partially_paid"

    if has_customer:
      await session.execute(
        text("""
          UPDATE invoices SET status = :status, paid_at = CASE WHEN :status = 'paid' THEN :paid_at ELSE paid_at END,
                 paid_amount = :paid, remaining_amount = :remaining, updated_at = now()
           WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
        """),
        {"status": new_status, "paid_at": paid_at, "paid": new_paid, "remaining": new_remaining, "id": invoice_id, "c": company},
      )
      payment_id = (
        await session.execute(
          text("""
            INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, exchange_rate,
                                          payment_exchange_rate, journal_entry_id, transaction_id, link_basis, link_evidence)
            VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:id AS uuid), :d, :amount, :currency, :rate, :payment_rate,
                    CAST(:je AS uuid), CAST(:tx AS uuid), :basis, NULL)
            RETURNING id
          """),
          {
            "u": caller,
            "c": company,
            "id": invoice_id,
            "d": tx_date,
            "amount": paid_in_invoice_currency,
            "currency": doc["currency"],
            "rate": doc["exchange_rate"],
            "payment_rate": payment_rate,
            "je": journal_entry_id,
            "tx": tx_id,
            "basis": link_basis,
          },
        )
      ).scalar_one()
      results.append(
        {
          "kind": "customer_invoice",
          "invoice_id": invoice_id,
          "payment_id": str(payment_id),
          "status": new_status,
          "paid_amount": new_paid,
          "remaining_amount": new_remaining,
          "amount": amount,
          "cross_currency": cross_currency,
        }
      )
    else:
      await session.execute(
        text("""
          UPDATE supplier_invoices SET status = :status, paid_at = CASE WHEN :status = 'paid' THEN :paid_at ELSE paid_at END,
                 paid_amount = :paid, remaining_amount = :remaining, payment_journal_entry_id = CAST(:je AS uuid), updated_at = now()
           WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
        """),
        {"status": new_status, "paid_at": paid_at, "paid": new_paid, "remaining": new_remaining, "je": journal_entry_id, "id": invoice_id, "c": company},
      )
      payment_id = (
        await session.execute(
          text("""
            INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, exchange_rate,
                                                   payment_exchange_rate, journal_entry_id, transaction_id, link_basis, link_evidence)
            VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:id AS uuid), :d, :amount, :currency, :rate, :payment_rate,
                    CAST(:je AS uuid), CAST(:tx AS uuid), :basis, NULL)
            RETURNING id
          """),
          {
            "u": caller,
            "c": company,
            "id": invoice_id,
            "d": tx_date,
            "amount": paid_in_invoice_currency,
            "currency": doc["currency"],
            "rate": doc["exchange_rate"],
            "payment_rate": payment_rate,
            "je": journal_entry_id,
            "tx": tx_id,
            "basis": link_basis,
          },
        )
      ).scalar_one()
      results.append(
        {
          "kind": "supplier_invoice",
          "supplier_invoice_id": invoice_id,
          "payment_id": str(payment_id),
          "status": new_status,
          "paid_amount": new_paid,
          "remaining_amount": new_remaining,
          "amount": amount,
          "cross_currency": cross_currency,
        }
      )

  # The transaction names its invoice only for a single allocation that covers it in full, with no row from before.
  single_full = len(ordered) == 1 and not debts and abs(net_settled - tx_abs) < _HALF_ORE
  await session.execute(
    text("""
      UPDATE transactions SET journal_entry_id = CAST(:je AS uuid), is_business = TRUE,
             reconciliation_method = NULL, link_basis = :basis, link_evidence = NULL,
             invoice_id = CAST(:invoice AS uuid), supplier_invoice_id = CAST(:supplier_invoice AS uuid),
             potential_invoice_id = NULL, potential_supplier_invoice_id = NULL, updated_at = now()
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
    """),
    {
      "je": journal_entry_id,
      "basis": link_basis,
      "invoice": ordered[0]["invoice_id"] if single_full and has_customer else None,
      "supplier_invoice": ordered[0]["supplier_invoice_id"] if single_full and has_supplier else None,
      "id": tx_id,
      "c": company,
    },
  )

  return {
    "ok": True,
    "journal_entry_id": journal_entry_id,
    "voucher_series": voucher_series,
    "voucher_number": voucher_number,
    "tx_id": tx_id,
    "allocations": results,
    "total_allocated": total_allocated,
    "total_fees": total_fees,
    "total_debts": total_debts,
    "cash_method": bool(cash_rows),
    "leftover": 0,
  }
