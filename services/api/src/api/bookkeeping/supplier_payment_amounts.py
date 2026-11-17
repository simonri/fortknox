"""The SEK a manual supplier payment clears off leverantörsskulder (244x) (port of
lib/bookkeeping/supplier-payment-amounts.ts, #2955).

A payment is entered in the invoice's currency, but the verifikat is in SEK, and under faktureringsmetoden the skuld
sits on 2440 at the SEK the registration booked. Every manual door (dashboard mark-paid, its preview, v1 mark-paid)
resolves the SEK here:

- SEK invoice: the amount itself.
- Foreign invoice with a registration verifikat: the ledger. What the invoice still carries on 244x is the live
  registration's 244x credit minus the 244x debits of its own payment vouchers (each followed to its live correction
  when stornoed). A full settlement clears exactly that; a part payment its share. The rate is never used.
- Foreign invoice without one (migrated from another system): its own booked rate; no rate is SI_FX_RATE_MISSING.

Links that contradict each other, a ledger figure more than 10 % from what the invoice's rate says, or an amount above
what a foreign invoice still owes are refused (SI_PAID_SEK_UNRESOLVED, VALIDATION_ERROR) rather than guessed. The SEK
that left the payment account is a separate input (`amountSek`); the difference is the realised kursdifferens
(3960/7960) buildSupplierInvoicePaymentLines books.

The arithmetic is the TS's doubles; SEK figures leave as Decimal (the double's shortest digits).
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.correction_chain import MAX_CHAIN_WALK
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_lines_by_entry_ids
from api.common.utils import chunk
from api.money import from_double, round_ore_double, to_double

SI_PAID_SEK_UNRESOLVED = "SI_PAID_SEK_UNRESOLVED"

type SupplierPaymentSekUnresolvedReason = Literal[
  # Reversed with no single correction, or never posted.
  "registration_voucher_not_live",
  # Another supplier invoice names the same registration verifikat.
  "registration_voucher_shared",
  # Payment rows without a voucher, or not adding up to paid_amount.
  "payment_history_mismatch",
  # A payment voucher that is missing, or reversed with no single correction.
  "payment_voucher_not_posted",
  # A payment voucher that also settles another supplier invoice.
  "payment_voucher_shared",
  # 244x carries nothing for an invoice the reskontra says is open.
  "no_liability_left",
  # 244x is more than the 10 % band away from remaining x exchange_rate.
  "ledger_rate_mismatch",
  # More than MAX_PAYMENT_ROWS payment rows, or more storno hops than CHAIN_HOP_BUDGET.
  "ledger_history_too_long",
]

_AP_ACCOUNT_PREFIX = "244"
# Same 10 % band as match_batch_allocate and link_supplier_invoice_to_voucher: outside it the SEK is a different skuld.
_LEDGER_RATE_BAND = 0.1
_ID_CHUNK = 100
_ORE_TOLERANCE = 0.005

MAX_PAYMENT_ROWS = 50
"""Fail-closed bound on the payment rows one resolution reads (the preview runs on every keystroke)."""
CHAIN_HOP_BUDGET = 2 * MAX_CHAIN_WALK
"""Fail-closed bound on the storno hops one resolution walks, across the registration and every payment voucher."""


def _d(value: Any) -> float:
  return 0.0 if value is None else to_double(value)


def _is_sek_invoice(currency: str | None) -> bool:
  return not currency or currency == "SEK"


def prorate_supplier_payment_sek(*, amount: Any, remaining: Any, remaining_sek: Any) -> Decimal:
  """prorateSupplierPaymentSek: the SEK a payment of `amount` (invoice currency) clears when the invoice still owes
  `remaining` (invoice currency) and carries `remaining_sek` on 244x. A full settlement clears exactly remaining_sek."""
  a, r, rs = _d(amount), _d(remaining), _d(remaining_sek)
  if a >= r - _ORE_TOLERANCE:
    return from_double(round_ore_double(rs))
  return from_double(round_ore_double((rs * a) / r))


def supplier_payment_sek_input_issue(
  *, currency: str | None, amount_sek: Any = None, exchange_rate_difference: Any = None, has_lines: bool = False
) -> dict[str, str] | None:
  """supplierPaymentSekInputIssue: the cross-field rules of the SEK inputs, shared by every door ({field, message} or
  None). None stands for the TS's undefined."""
  if amount_sek is None:
    return None
  if _is_sek_invoice(currency):
    return {"field": "amount_sek", "message": "amount_sek applies to foreign-currency invoices only: for a SEK invoice, amount is already in SEK."}
  if exchange_rate_difference is not None:
    return {
      "field": "amount_sek",
      "message": "Send amount_sek or exchange_rate_difference, not both: the kursdifferens is derived from amount_sek.",
    }
  if has_lines:
    return {"field": "amount_sek", "message": "amount_sek cannot be combined with lines: the edited rows already state every SEK amount."}
  return None


async def _rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings().all()]


async def _live_entry_id(session: AsyncSession, company_id: UUID | str, entry_id: str, budget: dict[str, int]) -> dict[str, Any]:
  """liveEntryId: follow a verifikat through storno corrections (correction_of_id) to the one posted now. {"id"},
  {"none": True} when there is no single live one, {"exhausted": True} when the shared hop budget runs out."""
  seen: set[str] = set()
  current_id = entry_id
  for _hop in range(MAX_CHAIN_WALK + 1):
    if current_id in seen:
      return {"none": True}
    seen.add(current_id)
    if budget["hops"] <= 0:
      return {"exhausted": True}
    budget["hops"] -= 1

    rows = await _rows(
      session,
      "SELECT id, status FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
      c=str(company_id),
      id=current_id,
    )
    if not rows:
      return {"none": True}
    row = rows[0]
    if row["status"] == "posted":
      return {"id": str(row["id"])}
    if row["status"] != "reversed":
      return {"none": True}

    corrections = await _rows(
      session,
      """
        SELECT id FROM journal_entries
         WHERE company_id = CAST(:c AS uuid) AND correction_of_id = CAST(:id AS uuid) AND status IN ('posted', 'reversed')
         LIMIT 2
      """,
      c=str(company_id),
      id=str(row["id"]),
    )
    if len(corrections) != 1:
      return {"none": True}
    current_id = str(corrections[0]["id"])
  return {"none": True}


async def load_supplier_invoice_remaining_sek(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any]) -> dict[str, Any]:
  """loadSupplierInvoiceRemainingSek: the SEK this invoice ({id, paid_amount, registration_journal_entry_id}) still
  carries on 244x, read off its linked vouchers ({"ok": True, "remainingSek"} or {"ok": False, "reason"}).
  Company-scoped at every step and bounded (MAX_PAYMENT_ROWS payment rows, CHAIN_HOP_BUDGET storno hops). Raises only
  on a read error."""
  c = str(company_id)
  invoice_id = str(invoice["id"])
  registration_id = str(invoice["registration_journal_entry_id"])
  budget = {"hops": CHAIN_HOP_BUDGET}

  live_registration = await _live_entry_id(session, c, registration_id, budget)
  if "exhausted" in live_registration:
    return {"ok": False, "reason": "ledger_history_too_long"}
  if "none" in live_registration:
    return {"ok": False, "reason": "registration_voucher_not_live"}
  live_id = live_registration["id"]

  shared_registration = await _rows(
    session,
    """
      SELECT id FROM supplier_invoices
       WHERE company_id = CAST(:c AS uuid) AND registration_journal_entry_id = CAST(:reg AS uuid) AND id <> CAST(:inv AS uuid)
       LIMIT 1
    """,
    c=c,
    reg=registration_id,
    inv=invoice_id,
  )
  if shared_registration:
    return {"ok": False, "reason": "registration_voucher_shared"}

  # One bounded read: one row past the cap says the history is too long.
  payments = await _rows(
    session,
    f"""
      SELECT id, amount, journal_entry_id FROM supplier_invoice_payments
       WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:inv AS uuid)
       ORDER BY id ASC LIMIT {MAX_PAYMENT_ROWS + 1}
    """,
    c=c,
    inv=invoice_id,
  )
  if len(payments) > MAX_PAYMENT_ROWS:
    return {"ok": False, "reason": "ledger_history_too_long"}
  paid_sum = 0.0
  for payment in payments:
    paid_sum += _d(payment["amount"])
  paid_per_rows = round_ore_double(paid_sum)
  if any(not payment["journal_entry_id"] for payment in payments) or abs(paid_per_rows - round_ore_double(_d(invoice.get("paid_amount")))) > _ORE_TOLERANCE:
    return {"ok": False, "reason": "payment_history_mismatch"}
  # Two rows of this invoice on one voucher share its 244x debit: count it once.
  payment_entry_ids = list(dict.fromkeys(str(payment["journal_entry_id"]) for payment in payments))
  if registration_id in payment_entry_ids or live_id in payment_entry_ids:
    return {"ok": False, "reason": "payment_history_mismatch"}

  # The vouchers whose 244x debits count: each payment voucher, or its live correction when it was stornoed.
  live_payment_entry_ids: dict[str, None] = {}
  for ids in chunk(payment_entry_ids, _ID_CHUNK):
    entries = await _rows(
      session,
      "SELECT id, status FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id ASC",
      c=c,
      ids=ids,
    )
    posted = {str(entry["id"]) for entry in entries if entry["status"] == "posted"}
    for entry_id in ids:
      live = {"id": entry_id} if entry_id in posted else await _live_entry_id(session, c, entry_id, budget)
      if "exhausted" in live:
        return {"ok": False, "reason": "ledger_history_too_long"}
      if "none" in live:
        return {"ok": False, "reason": "payment_voucher_not_posted"}
      if live["id"] == live_id:
        return {"ok": False, "reason": "payment_history_mismatch"}
      live_payment_entry_ids[live["id"]] = None

    # A batch voucher settles several invoices with no line-level link to each: its 244x debit cannot be attributed.
    shared = await _rows(
      session,
      """
        SELECT id FROM supplier_invoice_payments
         WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[])) AND supplier_invoice_id <> CAST(:inv AS uuid)
         LIMIT 1
      """,
      c=c,
      ids=ids,
      inv=invoice_id,
    )
    if shared:
      return {"ok": False, "reason": "payment_voucher_shared"}

  # Only ids verified in this company above reach the line read.
  def ap_lines(query: EntryLinesQuery) -> EntryLinesQuery:
    return query.where("account_number LIKE :ap_prefix", ap_prefix=f"{_AP_ACCOUNT_PREFIX}%")

  lines = await fetch_lines_by_entry_ids(session, [live_id, *live_payment_entry_ids], "id, journal_entry_id, debit_amount, credit_amount", ap_lines)
  carried = 0.0
  for line in lines:
    carried += _d(line["credit_amount"]) - _d(line["debit_amount"])
  remaining_sek = round_ore_double(carried)
  if remaining_sek <= 0:
    return {"ok": False, "reason": "no_liability_left"}
  return {"ok": True, "remainingSek": from_double(remaining_sek)}


async def resolve_supplier_payment_sek(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any], input_: Mapping[str, Any]) -> dict[str, Any]:
  """resolveSupplierPaymentSek: the SEK inputs of the 2440 clearing verifikat for a manual payment, what the doors
  hand createSupplierInvoicePaymentEntry / buildSupplierInvoicePaymentLines.

  input_: amount (invoice currency), amountSek? (SEK that left the payment account), exchangeRateDifference? (legacy
  v1). Returns {"ok": True, "clearingSek", "exchangeRateDifference"} (None for none) or {"ok": False, "code",
  "details"}. Validate the inputs with supplier_payment_sek_input_issue first.
  """
  amount = _d(input_["amount"])
  amount_sek = input_.get("amountSek")
  legacy_difference = input_.get("exchangeRateDifference")
  if _is_sek_invoice(invoice.get("currency")):
    # Unchanged: the amount is SEK already (`exchangeRateDifference || undefined`).
    return {"ok": True, "clearingSek": input_["amount"], "exchangeRateDifference": legacy_difference if legacy_difference else None}

  # More than the invoice still owes has no SEK on 244x behind it: refused rather than booked as a kursdifferens.
  remaining = _d(invoice.get("remaining_amount"))
  if amount > remaining + _ORE_TOLERANCE:
    return {
      "ok": False,
      "code": "VALIDATION_ERROR",
      "details": {
        "field": "amount",
        "message": "amount exceeds remaining_amount: a foreign-currency invoice cannot be overpaid.",
        "attempted": input_["amount"],
        "remaining_amount": from_double(remaining),
      },
    }

  if not invoice.get("registration_journal_entry_id"):
    rate = _d(invoice.get("exchange_rate"))
    if not rate > 0:
      return {"ok": False, "code": "SI_FX_RATE_MISSING", "details": {"invoice_currency": invoice.get("currency")}}
    clearing_sek = round_ore_double(amount * rate)
  else:
    ledger = await load_supplier_invoice_remaining_sek(
      session,
      company_id,
      {"id": invoice["id"], "paid_amount": invoice.get("paid_amount"), "registration_journal_entry_id": invoice["registration_journal_entry_id"]},
    )
    if not ledger["ok"]:
      return {"ok": False, "code": SI_PAID_SEK_UNRESOLVED, "details": {"reason": ledger["reason"], "invoice_currency": invoice.get("currency")}}
    ledger_sek = _d(ledger["remainingSek"])
    # The ledger is exact, but only for the skuld the invoice describes: a gap to the invoice's own rate beyond the band
    # is not a rate movement.
    rate = _d(invoice.get("exchange_rate"))
    if rate > 0:
      expected_sek = round_ore_double(remaining * rate)
      if abs(ledger_sek - expected_sek) > expected_sek * _LEDGER_RATE_BAND:
        return {
          "ok": False,
          "code": SI_PAID_SEK_UNRESOLVED,
          "details": {
            "reason": "ledger_rate_mismatch",
            "invoice_currency": invoice.get("currency"),
            "expected_sek": from_double(expected_sek),
            "ledger_sek": from_double(ledger_sek),
          },
        }
    clearing_sek = _d(prorate_supplier_payment_sek(amount=amount, remaining=remaining, remaining_sek=ledger_sek))

  difference = round_ore_double(clearing_sek - _d(amount_sek)) if amount_sek is not None else (_d(legacy_difference) if legacy_difference is not None else 0.0)
  return {"ok": True, "clearingSek": from_double(clearing_sek), "exchangeRateDifference": from_double(difference) if difference != 0 else None}
