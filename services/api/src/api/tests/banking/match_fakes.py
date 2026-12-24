"""Harness for the banking.api.02 matching route ports (link-journal-entry, match-invoice, match-supplier-invoice,
match-batch, ...).

The invoicing helpers these routes reach are owner stubs until invoicing lands; their TS behavior is installed here
while they are (fake_if_stubbed, from conftest.install), so the cases run the real port once the owner lands. Seams
the TS mocked outright (logMatchEvent, clearSettledInvoiceSuggestions, eventBus) are recorded by `Recorder`.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.ore_rounding import ore_settlement_residual
from api.currency import riksbanken
from api.events.bus import event_bus
from api.events.types import InvoicePaid, SupplierInvoicePaid, event
from api.invoices import clear_settled as clear_settled_module
from api.invoices import service as invoices_service
from api.money import ORE_ROUNDING_SETTLEMENT_MAX, ORE_TOLERANCE, js_math_round, round_ore, round_ore_double, to_double
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

# ── TS behavior of the invoicing stubs ──


def paid_at_from_date(payment_date: str) -> str:  # src/lib/invoices/paid-at.ts
  return f"{payment_date}T12:00:00Z"


async def emit_invoice_paid_if_settled(session: AsyncSession, params: dict[str, Any]) -> str:  # src/lib/invoices/paid-events.ts
  if params["newStatus"] != "paid":
    return "not_fully_paid"
  try:
    await event_bus.emit(
      event(
        InvoicePaid(
          invoice=params["invoice"],
          payment_amount=params["paymentAmount"],
          payment_date=params["paymentDate"],
          user_id=params["userId"],
          company_id=params["companyId"],
        )
      ),
      session=session,
    )
  except Exception:
    return "emit_failed"
  return "emitted"


async def record_invoice_payment_row(session: AsyncSession, params: dict[str, Any]) -> dict[str, Any]:  # src/lib/invoices/invoice-payment-row.ts
  invoice = params["invoice"]
  amount = round_ore(to_double(params["newPaidAmount"]) - to_double(invoice.get("paid_amount") or 0))
  exchange_rate = params["exchangeRate"] if "exchangeRate" in params else invoice.get("exchange_rate")
  try:
    async with session.begin_nested():
      row_id = (
        await session.execute(
          text("""
            INSERT INTO invoice_payments (
              user_id, company_id, invoice_id, payment_date, amount, currency, exchange_rate, journal_entry_id, transaction_id, notes
            )
            VALUES (:u, :c, :inv, CAST(CAST(:d AS text) AS date), :amount, :cur, :rate, :je, :tx, :notes) RETURNING id
          """),
          {
            "u": params["userId"],
            "c": params["companyId"],
            "inv": invoice["id"],
            "d": params["paymentDate"],
            "amount": amount,
            "cur": invoice.get("currency") or "SEK",
            "rate": exchange_rate,
            "je": params["journalEntryId"],
            "tx": params.get("transactionId"),
            "notes": params.get("notes"),
          },
        )
      ).scalar_one()
  except DBAPIError as e:
    code = getattr(e.orig, "sqlstate", None) or getattr(getattr(e.orig, "__cause__", None), "sqlstate", None)
    out: dict[str, Any] = {"ok": False, "error": str(e.orig)}
    if code:
      out["code"] = code
    return out
  return {"ok": True, "id": str(row_id)}


async def clear_settled_invoice_suggestions(
  session: AsyncSession, company_id: Any, kind: str, invoice_id: Any, options: dict[str, Any] | None = None
) -> None:  # src/lib/invoices/clear-settled-invoice-suggestions.ts
  column = {
    "invoice": "potential_invoice_id",
    "supplier_invoice": "potential_supplier_invoice_id",
    "rot_rut_payout_request": "potential_rot_rut_payout_request_id",
  }[kind]
  extra = " AND id <> CAST(:except AS uuid)" if options and options.get("exceptTransactionId") else ""
  try:
    async with session.begin_nested():
      await session.execute(
        text(f"UPDATE transactions SET {column} = NULL WHERE company_id = CAST(:c AS uuid) AND {column} = CAST(:inv AS uuid){extra}"),
        {"c": str(company_id), "inv": str(invoice_id), "except": (options or {}).get("exceptTransactionId")},
      )
  except DBAPIError:
    pass


async def log_match_event(session: AsyncSession, user_id: Any, transaction_id: Any, action: str, opts: dict[str, Any] | None = None) -> None:  # match-log.ts
  opts = opts or {}
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO payment_match_log (
            user_id, transaction_id, invoice_id, supplier_invoice_id, action, match_confidence, match_method, previous_state, new_state
          )
          VALUES (:u, :t, :inv, :sinv, :action, :conf, :method, CAST(:prev AS jsonb), CAST(:new AS jsonb))
        """),
        {
          "u": user_id,
          "t": transaction_id,
          "inv": opts.get("invoiceId"),
          "sinv": opts.get("supplierInvoiceId"),
          "action": action,
          "conf": opts.get("matchConfidence"),
          "method": opts.get("matchMethod"),
          "prev": json.dumps(opts["previousState"], default=str) if opts.get("previousState") is not None else None,
          "new": json.dumps(opts["newState"], default=str) if opts.get("newState") is not None else None,
        },
      )
  except Exception:
    pass


def plan_invoice_payment(invoice: dict[str, Any], payment: Any, opts: dict[str, Any] | None = None) -> dict[str, Any]:  # apply-invoice-payment.ts
  absorb = bool(opts and opts.get("absorbOreRounding") is True)
  paid = to_double(invoice.get("paid_amount") or 0)
  remaining = to_double(invoice["remaining_amount"]) if invoice.get("remaining_amount") is not None else to_double(invoice["total"]) - paid
  amount = to_double(payment)
  overshoot = round_ore_double(amount - remaining)
  over = overshoot >= float(ORE_ROUNDING_SETTLEMENT_MAX) if absorb else amount > remaining + float(ORE_TOLERANCE)
  if over:
    return {
      "ok": False,
      "code": "MATCH_AMOUNT_EXCEEDS_REMAINING",
      "details": {"transaction_amount": payment, "remaining_amount": round_ore_double(remaining), "excess": round_ore_double(amount - remaining)},
    }
  if absorb and ore_settlement_residual(remaining, amount) != 0:
    return {
      "ok": True,
      "plan": {"newPaidAmount": round_ore_double(paid + remaining), "newRemaining": 0, "isFullyPaid": True, "newStatus": "paid", "oreSettled": True},
    }
  new_paid = round_ore_double(paid + amount)
  new_remaining = max(0, round_ore_double(remaining - amount))
  fully = new_remaining <= 0
  return {
    "ok": True,
    "plan": {
      "newPaidAmount": new_paid,
      "newRemaining": new_remaining,
      "isFullyPaid": fully,
      "newStatus": "paid" if fully else "partially_paid",
      "oreSettled": False,
    },
  }


# src/lib/invoices/apply-supplier-payment.ts (planSupplierPayment, splitSupplierBankFee, planSupplierBankMatch), in the
# TS's double arithmetic. RESIDUAL_MAX_AMOUNT is lib/reconciliation/residual.ts's value.
RESIDUAL_MAX_AMOUNT = 5000.0
_ORE_MAX = float(ORE_ROUNDING_SETTLEMENT_MAX)
_ORE_TOL = float(ORE_TOLERANCE)


def _num(value: Any) -> float | None:
  return None if value is None else to_double(value)


def _round2(x: float) -> float:
  """`Math.round(x * 100) / 100`."""
  return js_math_round(x * 100) / 100


def plan_supplier_payment(invoice: dict[str, Any], payment: float, opts: dict[str, Any] | None = None) -> dict[str, Any]:
  absorb = bool(opts and opts.get("absorbOreRounding") is True)
  paid = _num(invoice.get("paid_amount")) or 0.0
  remaining = _num(invoice.get("remaining_amount"))
  current_remaining = remaining if remaining is not None else to_double(invoice["total"]) - paid
  overshoots = round_ore_double(payment - current_remaining) >= _ORE_MAX if absorb else payment > current_remaining + _ORE_TOL
  if overshoots:
    return {
      "ok": False,
      "code": "MATCH_SI_AMOUNT_EXCEEDS_REMAINING",
      "details": {
        "transaction_amount": payment,
        "remaining_amount": round_ore_double(current_remaining),
        "excess": round_ore_double(payment - current_remaining),
      },
    }
  diff = round_ore_double(current_remaining - payment)
  if absorb and abs(diff) < _ORE_MAX:
    return {
      "ok": True,
      "plan": {
        "newPaidAmount": round_ore_double(paid + current_remaining),
        "newRemaining": 0,
        "isFullyPaid": True,
        "newStatus": "paid",
        "oreSettled": abs(diff) >= _ORE_TOL,
      },
    }
  new_paid = round_ore_double(paid + payment)
  new_remaining = max(0, round_ore_double(current_remaining - payment))
  fully = new_remaining <= 0
  return {
    "ok": True,
    "plan": {
      "newPaidAmount": new_paid,
      "newRemaining": new_remaining,
      "isFullyPaid": fully,
      "newStatus": "paid" if fully else "partially_paid",
      "oreSettled": False,
    },
  }


def split_supplier_bank_fee(payment_amount: float, remaining: float, bank_sek: float | None, invoice_rate: float | None, absorb: bool) -> dict[str, Any]:
  unchanged = {"paymentAmount": payment_amount, "bankSek": bank_sek, "feeSek": 0}
  excess = round_ore_double(payment_amount - remaining)
  within = excess < _ORE_MAX if absorb else payment_amount <= remaining + _ORE_TOL
  if within:
    return unchanged
  if bank_sek is not None:
    fee: float | None = round_ore_double((bank_sek * excess) / payment_amount)
  elif invoice_rate is not None and invoice_rate > 0:
    fee = round_ore_double(excess * invoice_rate)
  else:
    fee = None
  if fee is None or fee <= 0 or fee > RESIDUAL_MAX_AMOUNT:
    return unchanged
  return {"paymentAmount": round_ore_double(remaining), "bankSek": round_ore_double(bank_sek - fee) if bank_sek is not None else None, "feeSek": fee}


def plan_supplier_bank_match(args: Mapping[str, Any]) -> dict[str, Any]:
  invoice, transaction = args["invoice"], args["transaction"]
  accounting_method = args.get("accountingMethod") or "accrual"
  tx_amount_abs = abs(to_double(transaction["amount"]))
  stored_remaining = _num(invoice.get("remaining_amount"))
  paid = _num(invoice.get("paid_amount"))
  remaining = stored_remaining if stored_remaining is not None else round_ore_double(to_double(invoice["total"]) - (paid or 0))
  same_currency = transaction["currency"] == invoice["currency"]
  is_pure_sek = transaction["currency"] == "SEK" and invoice["currency"] == "SEK"
  amount_sek = _num(transaction.get("amount_sek"))
  bank_sek_row = tx_amount_abs if transaction["currency"] == "SEK" else abs(amount_sek) if amount_sek is not None else None

  invoice_rate_raw = _num(invoice.get("exchange_rate"))
  fee_split = (
    split_supplier_bank_fee(tx_amount_abs, remaining, bank_sek_row, 1.0 if invoice["currency"] == "SEK" else invoice_rate_raw, is_pure_sek)
    if same_currency
    else None
  )
  bank_fee_sek = fee_split["feeSek"] if fee_split else 0
  payment_invoice_currency = fee_split["paymentAmount"] if fee_split else remaining

  ledger = plan_supplier_payment(
    {"total": invoice["total"], "paid_amount": invoice.get("paid_amount"), "remaining_amount": remaining},
    payment_invoice_currency,
    {"absorbOreRounding": is_pure_sek},
  )
  if not ledger["ok"]:
    return {"ok": False, "code": ledger["code"], "details": ledger["details"]}

  invoice_fx_rate = invoice_rate_raw
  if invoice["currency"] == "SEK":
    booked_sek: float | None = payment_invoice_currency
  elif invoice_fx_rate and invoice_fx_rate > 0:
    booked_sek = _round2(payment_invoice_currency * invoice_fx_rate)
  else:
    booked_sek = None

  bank_sek_stored = fee_split["bankSek"] if fee_split else bank_sek_row
  actual_bank_sek = bank_sek_stored if bank_sek_stored is not None else booked_sek
  if actual_bank_sek is None:
    return {"ok": False, "code": "SI_FX_RATE_MISSING", "details": {"transaction_currency": transaction["currency"], "invoice_currency": invoice["currency"]}}
  original_booked_sek = booked_sek if booked_sek is not None else actual_bank_sek
  exchange_rate_difference = _round2(original_booked_sek - actual_bank_sek)

  full_settlement = (not same_currency) or ledger["plan"]["isFullyPaid"]
  invoice_already_booked = bool(invoice.get("registration_journal_entry_id"))
  use_cash_entry = not invoice_already_booked and accounting_method == "cash"

  if use_cash_entry and exchange_rate_difference != 0 and not full_settlement:
    return {
      "ok": False,
      "code": "MATCH_SI_CASH_FX_UNSUPPORTED",
      "details": {"exchangeRateDifference": exchange_rate_difference, "invoiceCurrency": invoice["currency"], "transactionCurrency": transaction["currency"]},
    }
  cash_block = cash_partial_block_reason(
    invoice_already_booked=invoice_already_booked,
    accounting_method=accounting_method,
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=full_settlement,
  )
  if cash_block:
    return {
      "ok": False,
      "code": "SI_CASH_PARTIAL_UNSUPPORTED",
      "details": {"reason": cash_block, "payment_amount": tx_amount_abs, "remaining_amount": remaining},
    }

  if use_cash_entry:
    settled_bank_sek = actual_bank_sek if is_pure_sek or exchange_rate_difference != 0 else None
    if settled_bank_sek is None and invoice["currency"] != "SEK" and booked_sek is None:
      return {"ok": False, "code": "SI_FX_RATE_MISSING", "details": {"transaction_currency": transaction["currency"], "invoice_currency": invoice["currency"]}}
    booking: dict[str, Any] = {"kind": "cash", "settledBankSek": settled_bank_sek, "bankFeeSek": bank_fee_sek}
  elif is_pure_sek:
    booking = {"kind": "clearing", "paymentAmount": actual_bank_sek, "sekClearingDebt": remaining, "bankFeeSek": bank_fee_sek}
  elif exchange_rate_difference != 0:
    booking = {"kind": "clearing", "paymentAmount": original_booked_sek, "exchangeRateDifference": exchange_rate_difference, "bankFeeSek": bank_fee_sek}
  else:
    booking = {"kind": "clearing", "paymentAmount": actual_bank_sek, "bankFeeSek": bank_fee_sek}

  return {
    "ok": True,
    "plan": {
      **ledger["plan"],
      "settledAmount": round_ore_double(ledger["plan"]["newPaidAmount"] - (paid or 0)),
      "bankFeeSek": bank_fee_sek,
      "booking": booking,
    },
  }


async def emit_supplier_invoice_paid_if_settled(session: AsyncSession, params: dict[str, Any]) -> str:  # src/lib/invoices/paid-events.ts
  if params["newStatus"] != "paid":
    return "not_fully_paid"
  try:
    await event_bus.emit(
      event(
        SupplierInvoicePaid(
          supplier_invoice=params["supplierInvoice"], payment_amount=params["paymentAmount"], user_id=params["userId"], company_id=params["companyId"]
        )
      ),
      session=session,
    )
  except Exception:
    return "emit_failed"
  return "emitted"


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  for name, fake in (
    ("plan_supplier_bank_match", plan_supplier_bank_match),
    ("emit_supplier_invoice_paid_if_settled", emit_supplier_invoice_paid_if_settled),
    ("plan_invoice_payment", plan_invoice_payment),
    ("paid_at_from_date", paid_at_from_date),
    ("emit_invoice_paid_if_settled", emit_invoice_paid_if_settled),
    ("record_invoice_payment_row", record_invoice_payment_row),
    ("clear_settled_invoice_suggestions", clear_settled_invoice_suggestions),
    ("log_match_event", log_match_event),
  ):
    fake_if_stubbed(monkeypatch, invoices_service, name, fake)
  # The invoice line builders' invoicing helpers (bookkeeping's TS-behaviour fakes).
  from api.tests.bookkeeping import invoice_fakes

  for name, fake in (
    ("get_vat_treatment_for_rate", invoice_fakes.get_vat_treatment_for_rate),
    ("compute_deduction", invoice_fakes.compute_deduction),
    ("get_display_total", invoice_fakes.get_display_total),
  ):
    fake_if_stubbed(monkeypatch, invoices_service, name, fake)
  # The supplier-invoice payment builders' purchasing and vat helpers (bookkeeping's TS-behaviour fakes).
  from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs

  fake_supplier_owner_stubs(monkeypatch)


# ── Recorded seams (the TS's vi.fn() mocks) ──


@dataclass
class Recorder:
  match_log: list[tuple[Any, ...]] = field(default_factory=list)
  cleared: list[tuple[Any, ...]] = field(default_factory=list)
  events: list[Any] = field(default_factory=list)

  def event_types(self) -> list[str]:
    return [e.type for e in self.events]


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
  r = Recorder()

  async def log_event(session: Any, user_id: Any, transaction_id: Any, action: str, opts: Any = None) -> None:
    r.match_log.append((str(user_id), str(transaction_id), action, opts))

  async def clear(session: Any, company_id: Any, kind: str, invoice_id: Any, options: Any = None) -> None:
    r.cleared.append((str(company_id), kind, str(invoice_id), options))

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> None:
    r.events.append(evt)

  monkeypatch.setattr(invoices_service, "log_match_event", log_event)
  monkeypatch.setattr(invoices_service, "clear_settled_invoice_suggestions", clear)
  # clear_settled_batch_allocation_suggestions (ported by invoicing.api.04) calls the helper inside its own module.
  monkeypatch.setattr(clear_settled_module, "clear_settled_invoice_suggestions", clear)
  monkeypatch.setattr(event_bus, "emit", emit)
  return r


# ── Rows ──


async def insert_customer(session: AsyncSession, company: UUID, user_id: UUID, name: str = "Test AB") -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name) VALUES (:id, :u, :c, :n)"), {"id": customer_id, "u": user_id, "c": company, "n": name}
  )
  return customer_id


async def insert_invoice(
  session: AsyncSession,
  company: UUID,
  user_id: UUID,
  *,
  status: str = "sent",
  total: Decimal | int | float = 1000,
  paid_amount: Decimal | int | float | None = 0,
  remaining_amount: Decimal | int | float | None = None,
  currency: str = "SEK",
  invoice_number: str = "F-2024001",
  invoice_date: date = date(2026, 5, 1),
  customer_id: UUID | None = None,
  **columns: Any,
) -> UUID:
  """An invoices row (with a customer unless one is given)."""
  customer_id = customer_id or await insert_customer(session, company, user_id)
  values: dict[str, Any] = {
    "id": uuid4(),
    "user_id": user_id,
    "company_id": company,
    "customer_id": customer_id,
    "invoice_number": invoice_number,
    "invoice_date": invoice_date,
    "due_date": invoice_date,
    "status": status,
    "total": Decimal(str(total)),
    "paid_amount": None if paid_amount is None else Decimal(str(paid_amount)),
    "remaining_amount": Decimal(str(total)) if remaining_amount is None else Decimal(str(remaining_amount)),
    "currency": currency,
    # makeInvoice's defaults (src/tests/helpers): 10 000 net + 2 500 moms at 25 %.
    "subtotal": Decimal(10000),
    "vat_amount": Decimal(2500),
    "vat_rate": Decimal(25),
    "vat_treatment": "standard_25",
    **columns,
  }
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO invoices ({cols}) VALUES ({params})"), values)
  return values["id"]


async def insert_items(session: AsyncSession, invoice_id: UUID, items: list[dict[str, Any]]) -> None:
  """invoice_items rows (vat_rate, line_total, vat_amount, ...), in the given order."""
  for i, item in enumerate(items):
    values = {"invoice_id": invoice_id, "sort_order": i, "description": item.get("description", f"Rad {i + 1}"), **item}
    cols = ", ".join(values)
    params = ", ".join(f":{k}" for k in values)
    await session.execute(text(f"INSERT INTO invoice_items ({cols}) VALUES ({params})"), values)


_ARRIVAL = iter(range(1, 10**6))


async def insert_supplier(session: AsyncSession, company: UUID, user_id: UUID, *, name: str = "Leverantor AB", supplier_type: str = "swedish_business") -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country) VALUES (:id, :u, :c, :name, :type, 'SE')"),
    {"id": supplier_id, "u": user_id, "c": company, "name": name, "type": supplier_type},
  )
  return supplier_id


async def insert_supplier_invoice(
  session: AsyncSession,
  company: UUID,
  user_id: UUID,
  *,
  status: str = "registered",
  total: Decimal | int | float = 1000,
  paid_amount: Decimal | int | float = 0,
  remaining_amount: Decimal | int | float | None = None,
  currency: str = "SEK",
  supplier_id: UUID | None = None,
  supplier_type: str = "swedish_business",
  supplier_name: str = "Leverantor AB",
  **columns: Any,
) -> UUID:
  """A supplier_invoices row (with a supplier unless one is given); `default_dimensions` as a dict."""
  supplier_id = supplier_id or await insert_supplier(session, company, user_id, name=supplier_name, supplier_type=supplier_type)
  if isinstance(columns.get("default_dimensions"), dict):
    columns["default_dimensions"] = json.dumps(columns["default_dimensions"])
  values: dict[str, Any] = {
    "id": uuid4(),
    "user_id": user_id,
    "company_id": company,
    "supplier_id": supplier_id,
    "arrival_number": next(_ARRIVAL),
    "supplier_invoice_number": "LF-100",
    "invoice_date": date(2026, 4, 1),
    "due_date": date(2026, 5, 1),
    "status": status,
    "currency": currency,
    "total": Decimal(str(total)),
    "paid_amount": Decimal(str(paid_amount)),
    "remaining_amount": Decimal(str(total)) if remaining_amount is None else Decimal(str(remaining_amount)),
    **columns,
  }
  cols = ", ".join(values)
  params = ", ".join(f"CAST(:{k} AS jsonb)" if k == "default_dimensions" else f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO supplier_invoices ({cols}) VALUES ({params})"), values)
  return values["id"]


async def insert_supplier_items(session: AsyncSession, supplier_invoice_id: UUID, items: list[dict[str, Any]]) -> None:
  """supplier_invoice_items rows (account_number, line_total, vat_rate, vat_amount, ...), in the given order."""
  for i, item in enumerate(items):
    values = {"supplier_invoice_id": supplier_invoice_id, "sort_order": i, "description": item.get("description", f"Rad {i + 1}"), **item}
    cols = ", ".join(values)
    params = ", ".join(f":{k}" for k in values)
    await session.execute(text(f"INSERT INTO supplier_invoice_items ({cols}) VALUES ({params})"), values)


class PaymentDayRate:
  """fetchExchangeRate's answer: the TS mocked the network read, and None falls back to the invoice's own rate."""

  def __init__(self) -> None:
    self.value: Decimal | None = None

  async def __call__(self, *_: Any) -> Any:
    return None if self.value is None else {"rate": self.value}


@pytest.fixture(autouse=True)
def payment_day_rate(monkeypatch: pytest.MonkeyPatch) -> PaymentDayRate:
  rate = PaymentDayRate()
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", rate)
  return rate
