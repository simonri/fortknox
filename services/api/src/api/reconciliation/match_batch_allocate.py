"""Port of the `match_batch_allocate(p_tx_id, p_allocations, p_company_id, p_user_id)` RPC (db_objects: reconciliation,
python_service; SECURITY DEFINER), from its latest body (20260929015251_match_batch_allocate_series_from_settings over
20260928201100's document dimensions, 20260921180432's settlement account, 20260824120000's öre settlement and
20260817150000's service actor), with the fee rows of 20261028231700 ported ahead of reconciliation.delta.06, which owns
the rest of the body at the f55bc8614 pin.

One bank transaction is booked against N customer invoices OR N supplier invoices as one verifikat: per allocation a
1510 credit / 2440 debit (a cross-currency invoice at its booked SEK with the FX difference on 3960/7960; a sub-krona
difference in the same currency settles the invoice in full with the residual on 3740, #1717), then a payment service's
fee rows (issue #131: the invoices less the fees equal a payout, plus the fees a payment), then one bank leg on
capture_bank_booking_context's settlement account. Each invoice advances (paid_amount, remaining_amount, status,
paid_at at UTC noon of the bank date) and gets its payment row; the transaction points at the verifikat.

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
all is the caller with no JWT, refused like one.

Numeric math is Postgres numeric: ROUND(x * 100) / 100 rounds half away from zero (Decimal ROUND_HALF_UP).
"""

import json
import re
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.common.db.context import current_db_context
from api.dimensions.service import coerce_dimensions_bag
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

_MAX_FEE_ROWS = 5
_FEE_ACCOUNT = re.compile(r"6[0-9]{3}")


def _round2(value: Decimal) -> Decimal:
  """`ROUND(x * 100) / 100` on numeric."""
  return (value * _HUNDRED).quantize(_ONE, rounding=ROUND_HALF_UP) / _HUNDRED


def _round6(value: Decimal) -> Decimal:
  """`ROUND(x * 1000000) / 1000000` on numeric."""
  return (value * _MILLION).quantize(_ONE, rounding=ROUND_HALF_UP) / _MILLION


def _sql_eq(a: Any, b: Any) -> bool | None:
  """SQL `a = b`: NULL when either side is NULL (an IF on it takes the ELSE branch)."""
  if a is None or b is None:
    return None
  return a == b


def _sql_ne(a: Any, b: Any) -> bool | None:
  if a is None or b is None:
    return None
  return a != b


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


def _fx_refusal(
  index: int, id_key: str, target: str, amount: Decimal, remaining: Decimal, currency: Any, rate: Any, same: bool | None
) -> dict[str, Any] | None:
  """The per-invoice amount checks the validation loop runs for both kinds (the same SQL on each side)."""
  if same:
    # #1717: a sub-krona overshoot is öresavrundning, absorbed into 3740 below; >= 1.00 kr is a real overpayment.
    if _round2(amount - remaining) >= _ONE:
      return _refused("BATCH_OVERSHOOT", {"index": index, id_key: target, "requested": amount, "remaining": remaining})
    return None
  if rate is None or rate <= 0 or rate >= _FX_RATE_CEILING:
    return _refused("BATCH_FX_RATE_MISSING", {"index": index, id_key: target, "invoice_currency": currency})
  booked_sek = _round2(remaining * rate)
  if abs(amount - booked_sek) > booked_sek * _FX_BAND:
    return _refused("BATCH_FX_DEVIATION_TOO_LARGE", {"index": index, id_key: target, "allocation_amount": amount, "expected_sek": booked_sek})
  return None


async def _fee_rows(session: AsyncSession, company: str, fee_lines: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
  """The fee rows (20261028231700): at most five, each a debit on an active class 6 cost account of the company's chart in
  whole öre. An exempt payment service (ML 10 kap. 33 §): no VAT line, and no momsdeklaration ruta reads class 6."""
  if fee_lines is None:
    return [], None
  if not isinstance(fee_lines, list | tuple) or len(fee_lines) > _MAX_FEE_ROWS:
    return [], _refused("BATCH_FEE_INVALID", {"reason": "at_most_five_rows"})
  fees: list[dict[str, Any]] = []
  for index, fee in enumerate(fee_lines):
    raw = fee.get("amount") if isinstance(fee, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, int | float | Decimal):
      return [], _refused("BATCH_FEE_INVALID", {"index": index})
    amount = Decimal(str(raw))
    if not amount.is_finite():
      return [], _refused("BATCH_FEE_INVALID", {"index": index})
    if amount <= 0 or amount != _round2(amount):
      return [], _refused("BATCH_FEE_INVALID", {"index": index, "amount": amount})
    account = _str(fee.get("account"))
    active = (
      await _one(
        session,
        "SELECT 1 AS one FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = :a AND is_active",
        {"c": company, "a": account},
      )
      if account is not None and _FEE_ACCOUNT.fullmatch(account)
      else None
    )
    if active is None:
      return [], _refused("BATCH_FEE_ACCOUNT_INVALID", {"index": index, "account": account})
    fees.append({"account": account, "amount": amount, "description": ((_str(fee.get("description")) or "").strip(" ") or "Avgift betaltjänst")[:100]})
  return fees, None


async def match_batch_allocate(
  session: AsyncSession,
  transaction_id: UUID | str,
  allocations: Any,
  company_id: UUID | str,
  user_id: UUID | str | None = None,
  *,
  fee_lines: Any = None,
) -> dict[str, Any]:
  """The RPC. `allocations` items are {kind: 'customer_invoice', invoice_id, amount} or {kind: 'supplier_invoice',
  supplier_invoice_id, amount}. Returns {ok: True, journal_entry_id, voucher_series, voucher_number, tx_id,
  allocations: [{kind, invoice_id | supplier_invoice_id, payment_id, status, paid_amount, remaining_amount, amount,
  cross_currency}], total_allocated, total_fees, leftover: 0} or {ok: False, code, details?}. `fee_lines` (p_fee_lines):
  [{account, amount, description?}] as payoutFeeLines builds them, None for no fees."""
  async with session.begin_nested():
    return await _match_batch_allocate(session, str(transaction_id), allocations, str(company_id), user_id, fee_lines)


async def _match_batch_allocate(
  session: AsyncSession, tx_id: str, allocations: Any, company: str, user_id: UUID | str | None, fee_lines: Any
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
  if tx["journal_entry_id"] is not None:
    return _refused("BATCH_TX_ALREADY_BOOKED", {"journal_entry_id": str(tx["journal_entry_id"])})
  if tx["amount"] == 0:
    return _refused("BATCH_TX_ZERO_AMOUNT")
  tx_amount: Decimal = tx["amount"]
  tx_abs = abs(tx_amount)
  tx_date: date = tx["date"]
  tx_date_short = tx_date.isoformat()[:10]
  tx_currency = tx["currency"]

  array_kind, ordered = await _ordered_allocations(session, allocations)
  if array_kind != "array" or not ordered:
    return _refused("BATCH_NO_ALLOCATIONS")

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
      remaining = invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"]
      refusal = _fx_refusal(
        index,
        "invoice_id",
        invoice_id,
        amount,
        remaining,
        invoice["currency"],
        invoice["exchange_rate"],
        _sql_eq(invoice["currency"], tx_currency),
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
      refusal = _fx_refusal(
        index,
        "supplier_invoice_id",
        supplier_invoice_id,
        amount,
        remaining,
        si["currency"],
        si["exchange_rate"],
        _sql_eq(si["currency"], tx_currency),
      )
      if refusal is not None:
        return refusal
    else:
      return _refused("BATCH_INVALID_KIND", {"index": index, "kind": kind})

  if has_customer and has_supplier:
    return _refused("BATCH_MIXED_KINDS_UNSUPPORTED")

  fees, refusal = await _fee_rows(session, company, fee_lines)
  if refusal is not None:
    return refusal
  total_fees = sum((fee["amount"] for fee in fees), _ZERO)
  if fees and total_fees >= total_allocated:
    return _refused("BATCH_FEE_TOO_LARGE", {"fees": total_fees, "allocated": total_allocated})
  # A payout is the invoices less the fees the provider withheld; a payment is the invoices plus the fees the bank charged
  # on top.
  net_settled = total_allocated - total_fees if has_customer else total_allocated + total_fees

  if net_settled > tx_abs + _HALF_ORE:
    return _refused("BATCH_AMOUNT_EXCEEDS_TX", {"allocated": total_allocated, "fees": total_fees, "tx_amount_abs": tx_abs})
  if net_settled < tx_abs - _HALF_ORE:
    return _refused("BATCH_AMOUNT_BELOW_TX", {"allocated": total_allocated, "fees": total_fees, "tx_amount_abs": tx_abs})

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
  # external one for a self-billed invoice), the name part left off when there is none. Two or more: samling.
  if len(ordered) == 1:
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
  source_type = "invoice_paid" if has_customer else "supplier_invoice_paid"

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
        "currency": tx_currency,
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
          SELECT invoice_number AS number, NULL AS supplier_name, currency, exchange_rate, remaining_amount, total, default_dimensions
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
    currency = doc["currency"]
    rate = doc["exchange_rate"]

    if has_customer:
      if _sql_eq(currency, tx_currency):
        # #1717: inside the öre band clear the FULL remaining off 1510 and let 3740 carry the residual. Short-paid is
        # Dr 3740 (förlust), over-paid Cr 3740 (vinst).
        ore_diff = _round2(remaining - amount)
        if ore_diff != 0 and abs(ore_diff) < _ONE:
          line("1510", _ZERO, _round2(remaining), f"Faktura {number_short}", doc_dims)
          if ore_diff > 0:
            line("3740", ore_diff, _ZERO, "Öresavrundning", doc_dims)
          else:
            line("3740", _ZERO, abs(ore_diff), "Öresavrundning", doc_dims)
        else:
          line("1510", _ZERO, amount, f"Faktura {number_short}", doc_dims)
      else:
        booked_sek = _round2(remaining * rate)
        fx_diff = _round2(booked_sek - amount)
        # `'(' || currency || ')'`: a NULL currency makes the whole text NULL.
        line("1510", _ZERO, booked_sek, f"Faktura {number_short} ({currency})" if currency is not None else None, doc_dims)
        if abs(fx_diff) > _HALF_ORE:
          if fx_diff > 0:
            line("7960", fx_diff, _ZERO, f"Valutakursförlust {number_short}", doc_dims)
          else:
            line("3960", _ZERO, abs(fx_diff), f"Valutakursvinst {number_short}", doc_dims)
    else:
      supplier_text = f"{doc['supplier_name'] or ''} - {number_short}"
      if _sql_eq(currency, tx_currency):
        # #1717, supplier mirror: paid less than owed is Cr 3740 (vinst), more Dr 3740 (förlust).
        ore_diff = _round2(remaining - amount)
        if ore_diff != 0 and abs(ore_diff) < _ONE:
          line("2440", _round2(remaining), _ZERO, supplier_text.strip(" -"), doc_dims)
          if ore_diff > 0:
            line("3740", _ZERO, ore_diff, "Öresavrundning", doc_dims)
          else:
            line("3740", abs(ore_diff), _ZERO, "Öresavrundning", doc_dims)
        else:
          line("2440", amount, _ZERO, supplier_text.strip(" -"), doc_dims)
      else:
        booked_sek = _round2(remaining * rate)
        fx_diff = _round2(booked_sek - amount)
        line("2440", booked_sek, _ZERO, f"{supplier_text} ({currency})".strip(" -") if currency is not None else None, doc_dims)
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
  committed = await engine.commit_entry(session, company, caller, journal_entry_id)
  voucher_number = committed["voucher_number"]

  paid_at = datetime.combine(tx_date, time(12), tzinfo=UTC)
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
    if _sql_eq(doc["currency"], tx_currency):
      # #1717: inside the öre band the payment records the FULL remaining, so the invoice lands on 0 and 'paid'.
      remaining = _round2(open_amount)
      ore_diff = _round2(remaining - amount)
      paid_in_invoice_currency = remaining if ore_diff != 0 and abs(ore_diff) < _ONE else amount
      payment_rate = None
    else:
      paid_in_invoice_currency = open_amount
      # The effective payment-day rate, SEK paid / foreign remaining.
      payment_rate = _round6(amount / paid_in_invoice_currency) if paid_in_invoice_currency > 0 else None

    new_paid = _round2((doc["paid_amount"] if doc["paid_amount"] is not None else _ZERO) + paid_in_invoice_currency)
    new_remaining = max(_ZERO, _round2(open_amount - paid_in_invoice_currency))
    new_status = "paid" if new_remaining <= _HALF_ORE else "partially_paid"
    cross_currency = _sql_ne(doc["currency"], tx_currency)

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
                                          payment_exchange_rate, journal_entry_id, transaction_id)
            VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:id AS uuid), :d, :amount, :currency, :rate, :payment_rate,
                    CAST(:je AS uuid), CAST(:tx AS uuid))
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
                                                   payment_exchange_rate, journal_entry_id, transaction_id)
            VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:id AS uuid), :d, :amount, :currency, :rate, :payment_rate,
                    CAST(:je AS uuid), CAST(:tx AS uuid))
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

  # The transaction names its invoice only for a single allocation that covers it in full.
  single_full = len(ordered) == 1 and abs(net_settled - tx_abs) < _HALF_ORE
  await session.execute(
    text("""
      UPDATE transactions SET journal_entry_id = CAST(:je AS uuid), is_business = TRUE,
             invoice_id = CAST(:invoice AS uuid), supplier_invoice_id = CAST(:supplier_invoice AS uuid),
             potential_invoice_id = NULL, potential_supplier_invoice_id = NULL, updated_at = now()
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
    """),
    {
      "je": journal_entry_id,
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
    "leftover": 0,
  }
