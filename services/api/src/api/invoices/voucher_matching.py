# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Link an existing posted verifikat to a customer invoice as its payment row (at f55bc8614 by invoicing.delta.13):

- src/lib/invoices/voucher-matching.ts: findMatchingVouchersForInvoice, validateVoucherForInvoiceLink and the
  linkInvoiceToVoucher wrapper.
- the `link_invoice_to_voucher(p_invoice_id, p_journal_entry_id, p_user_id, p_company_id, p_notes, p_amount, p_actor_type,
  p_actor_label, p_event_ids, p_event_mode)` RPC (db_objects: invoicing, python_service; SECURITY DEFINER), statement by
  statement from its latest body. The actor is the commit actor of the scope.

The matched side follows the INVOICE's own booking (api.invoices.invoice_settlement_side): the 151x credit for an invoice
that sits on kundfordringar, the 19xx debit (or the owner's 2013) for a kontantmetod invoice that was never booked, on a
verifikat that books the invoice's sale or receivable. No new journal entry is created, except the RPC's FX residual
verifikat (a foreign invoice settled by a plain-SEK voucher), which goes through api.bookkeeping.engine (PLAN 4.3) as
match_batch_allocate's does, and the sale of an invoice a deferring company has not booked yet, which the Bokför step
books first (api.invoices.sale_first).

ONE VERIFIKAT MAY SETTLE SEVERAL INVOICES (a bankgiro bundle, a kundförlust booked for several), never for more than its
settlement side holds: payment rows that already point at it for other invoices have used part of it (crm#1434). A link may
state `amount`: this invoice's share, in the invoice's currency, bounded by the invoice's remainder and by what the voucher
has left. Without a stated share nothing is split on a guess: what the voucher has left must fit inside the invoice's
remainder (LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING otherwise).

The TS helpers compute on the doubles PostgREST handed them (floats here, roundOre as round_ore_double); the RPC computes
on Postgres numeric (Decimal, ROUND half away from zero).

RPC actor: Accounted's guard ran for a signed-in caller (JWT role anon/authenticated): a non-member got
LINK_VOUCHER_INVOICE_NOT_FOUND and the JWT sub, not p_user_id, became the payment row's user. Here a session with an
acting user (app.user_id) is that caller; a session without one is the trusted service path and takes `user_id`.
"""

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping.customer_invoice_underlag import anchor_customer_invoice_document
from api.bookkeeping.ledger_carried_sek import carried_sek_of
from api.bookkeeping.ledger_line_amount import document_currency, ledger_line_side_amount_in
from api.bookkeeping.ore_rounding import ore_settlement_residual
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.business_event_links import link_business_events_to_draft
from api.common.db.context import current_db_context
from api.common.link_basis import commit_actor_link_basis
from api.common.port_stub import PortStub
from api.currency.currency_utils import is_kronor_currency
from api.dimensions.service import coerce_dimensions_bag
from api.documents.carried_sek import document_carried_sek
from api.invoices.clear_settled import clear_settled_invoice_suggestions
from api.invoices.collection_forward_hook import schedule_collection_forward_drain
from api.invoices.customer_loss_doubtful import release_doubtful_reserve_after_change
from api.invoices.invoice_settlement_side import (
  AR_CREDIT_SIDE,
  SETTLEMENT_ACCOUNTS_BEYOND_PREFIX,
  invoice_line_posting_accounts,
  invoice_settlement_side,
  resolve_invoice_settlement_side,
  settles_on_account,
  voucher_books_sale,
  vouchers_booking_sale,
)
from api.invoices.paid_events import emit_invoice_paid_if_settled
from api.invoices.sale_first import SaleFirstContext, book_sale_before_settlement, plan_sale_before_settlement_by_id, sale_first_refusal_code
from api.invoices.sek_booked_settlement import sek_booked_settlement
from api.invoices.voucher_label import VoucherNumber
from api.invoices.voucher_matching_shared import (
  AMOUNT_TOLERANCE,
  DEFAULT_DATE_WINDOW_DAYS,
  EXCLUDED_SOURCE_TYPES,
  LINE_READ_ERRORS,
  SettlementSearchSide,
  VoucherPaymentUse,
  VoucherReference,
  VoucherScoreContext,
  VoucherShareFields,
  collect_settlement_vouchers,
  iso_date,
  line_read_message,
  locked_period_ids,
  number,
  rank_voucher_candidates,
  read_voucher,
  read_voucher_lines,
  score_named_voucher_candidate,
  score_voucher_candidate,
  sek_booked_reason,
  stored_remaining,
  used_amount,
  uses_another_currency,
  voucher_capacity,
  voucher_link_events,
  voucher_share_fields,
)
from api.money import round_ore_double, to_double
from api.reconciliation.bank_reconciliation import auto_reconcile_transaction_for_linked_voucher

log = structlog.get_logger("voucher-matching")

# Ids per IN list when reading the payment rows of candidate vouchers.
PAYMENT_ROW_CHUNK = 100


# ── voucher-matching.ts ──────────────────────────────────────────────────────────────────────────────────────────

type VoucherLinkErrorCode = Literal[
  "LINK_VOUCHER_INVOICE_NOT_FOUND",
  "LINK_VOUCHER_VOUCHER_NOT_FOUND",
  "LINK_VOUCHER_NOT_POSTED",
  "LINK_VOUCHER_NO_AR_CREDIT",
  "LINK_VOUCHER_NO_SALE",
  "LINK_VOUCHER_ALREADY_LINKED",
  "LINK_VOUCHER_FULLY_ALLOCATED",
  "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING",
  "LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
  "LINK_VOUCHER_AMOUNT_INVALID",
  "LINK_VOUCHER_CURRENCY_MISMATCH",
  "LINK_VOUCHER_INVOICE_FULLY_PAID",
  "LINK_VOUCHER_DB_ERROR",
]


class VoucherCandidate(VoucherShareFields):
  journal_entry_id: str
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str
  description: str
  ar_credit_amount: float
  """What this voucher can settle, always positive: the 151x credit, or the liquid-funds debit for a never-booked
  kontantmetod invoice, less what payment rows for other invoices have already used of it; in the INVOICE's currency, never
  the raw SEK ledger column. Kept under this name for API back-compat across both sides."""
  currency: str
  ar_line_currency: str | None
  period_locked: bool
  confidence: float
  match_reason: str


async def _voucher_payment_uses(session: AsyncSession, company_id: Any, journal_entry_ids: Sequence[str]) -> dict[str, list[VoucherPaymentUse]]:
  """The invoice_payments rows on the vouchers, per voucher, whichever invoice they belong to. A failed read is an empty
  chunk, as the TS's ignored `{ data }`."""
  by_entry: dict[str, list[VoucherPaymentUse]] = {}
  for i in range(0, len(journal_entry_ids), PAYMENT_ROW_CHUNK):
    try:
      async with session.begin_nested():
        found = await session.execute(
          text("""
            SELECT journal_entry_id::text AS journal_entry_id, invoice_id::text AS invoice_id, amount, currency
              FROM invoice_payments WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
          """),
          {"c": str(company_id), "ids": list(journal_entry_ids[i : i + PAYMENT_ROW_CHUNK])},
        )
        for row in found.mappings():
          by_entry.setdefault(row["journal_entry_id"], []).append({"invoice_id": row["invoice_id"], "amount": row["amount"], "currency": row["currency"]})
    except DBAPIError:
      continue
  return by_entry


async def find_matching_vouchers_for_invoice(
  session: AsyncSession,
  company_id: Any,
  invoice: Mapping[str, Any],
  *,
  limit: int = 10,
  date_window_days: int = DEFAULT_DATE_WINDOW_DAYS,
  include_shared: bool = False,
  voucher: VoucherNumber | None = None,
) -> list[VoucherCandidate]:
  """Posted journal entries that carry the invoice's settlement side and could plausibly be its payment, best first (the
  search and the scorer the supplier side shares: api.invoices.voucher_matching_shared). `invoice` carries id,
  invoice_number, currency, exchange_rate, total, paid_amount, remaining_amount, due_date and `customer` ({name}).

  A candidate is scored on what the voucher has LEFT, as the RPC settles it. `include_shared` also offers vouchers that have
  MORE left than the invoice needs and that nothing else ties to it: one verifikat that settles several invoices, linkable
  with a stated share (`link_amount`); only the surfaces where a person or an agent picks set it. `voucher` reads only the
  voucher a person named by its number, at any date."""
  remaining_amount = stored_remaining(invoice)
  if remaining_amount <= AMOUNT_TOLERANCE:
    return []

  invoice_id = str(invoice["id"])
  settlement = await resolve_invoice_settlement_side(session, company_id, invoice_id)
  log_context = {"companyId": str(company_id), "invoiceId": invoice_id}
  by_entry = await collect_settlement_vouchers(
    session,
    company_id,
    invoice,
    remaining_amount,
    SettlementSearchSide(
      account_prefix=settlement.account_prefix,
      also_accounts=SETTLEMENT_ACCOUNTS_BEYOND_PREFIX[settlement.side],
      entry_side=settlement.entry_side,
      bank_side=settlement.side == "bank_debit",
    ),
    window_days=date_window_days,
    # As the validator and the RPC: both sides settle in kronor. The 151x side books the kursdifferens, the 19xx side has
    # no receivable to book one against.
    sek_booked_allowed=True,
    voucher=voucher,
    log=log,
    log_context=log_context,
  )

  # On the 19xx side only a voucher that books this invoice's sale or receivable is offered, as the validator and the RPC
  # judge it (#146). A failed read offers nothing.
  if by_entry and settlement.side == "bank_debit":
    try:
      async with session.begin_nested():
        sales = await vouchers_booking_sale(session, invoice_id, list(by_entry))
    except LINE_READ_ERRORS as e:
      log.warning("sale guard read failed; no voucher candidates", **log_context, message=line_read_message(e))
      return []
    by_entry = {entry_id: found for entry_id, found in by_entry.items() if entry_id in sales}
  if not by_entry:
    return []

  invoice_currency = document_currency(invoice.get("currency"))
  rows = await _voucher_payment_uses(session, company_id, list(by_entry))
  used_by_entry: dict[str, float] = {}
  for entry_id in list(by_entry):
    capacity = voucher_capacity(by_entry[entry_id], rows.get(entry_id, []), invoice_id, invoice_currency)
    if capacity is None:
      del by_entry[entry_id]
      continue
    by_entry[entry_id].amount, used_by_entry[entry_id] = capacity
  if not by_entry:
    return []

  period_ids = list(dict.fromkeys(str(v.entry["fiscal_period_id"]) for v in by_entry.values()))
  locked_periods = await locked_period_ids(session, period_ids, log=log, log_context=log_context)

  customer = invoice.get("customer")
  context = VoucherScoreContext(
    currency=invoice.get("currency"),
    remaining_amount=remaining_amount,
    total=number(invoice.get("total")),
    due_date=iso_date(invoice["due_date"]),
    window_days=date_window_days,
    references=(VoucherReference("Fakturanummer", invoice.get("invoice_number"), counts_without_amount=True),),
    counterparty_name=customer.get("name") if isinstance(customer, Mapping) else None,
    counterparty_label="kundnamn",
    include_shared=include_shared,
  )
  score = score_named_voucher_candidate if voucher is not None else score_voucher_candidate
  candidates: list[VoucherCandidate] = []
  for entry_id, found in by_entry.items():
    on_sek = found.sek_booked is not None
    # A share is not on offer through the SEK-booked fallback: the validator and the RPC refuse one there.
    scored = score(found.entry, found.amount, found.line_currency, context, shareable=not on_sek)
    if scored is None:
      continue
    entry = found.entry
    candidates.append(
      {
        "journal_entry_id": entry_id,
        "voucher_series": entry["voucher_series"],
        "voucher_number": entry["voucher_number"],
        "entry_date": iso_date(entry["entry_date"]),
        "description": entry["description"],
        "ar_credit_amount": round_ore_double(found.amount),
        "currency": invoice.get("currency"),
        "ar_line_currency": found.line_currency,
        "period_locked": str(entry["fiscal_period_id"]) in locked_periods,
        "confidence": scored[0],
        "match_reason": sek_booked_reason(scored[1], found.sek_booked) if found.sek_booked is not None else scored[1],
        **voucher_share_fields(found.amount, used_by_entry[entry_id], remaining_amount, sek_booked=on_sek),
      }  # type: ignore[typeddict-item]
    )
  return rank_voucher_candidates(candidates, limit)


@dataclass(slots=True)
class ValidateResult:
  ok: bool
  code: VoucherLinkErrorCode | None = None
  details: dict[str, Any] | None = None
  ar_credit_amount: float = 0.0
  """What the voucher has left to settle, before this link."""
  ar_line_currency: str | None = None
  voucher: Mapping[str, Any] | None = None
  remaining_after: float = 0.0
  is_fully_paid: bool = False
  payment_amount: float = 0.0
  voucher_remaining_after: float = 0.0
  """What the voucher keeps for other invoices after this link."""


def _refused(code: VoucherLinkErrorCode, details: dict[str, Any] | None = None) -> ValidateResult:
  return ValidateResult(ok=False, code=code, details=details)


async def validate_voucher_for_invoice_link(
  session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], journal_entry_id: str, amount: Any = None
) -> ValidateResult:
  """Whether a journal entry can be linked as payment for an invoice, with the RPC's guards in the RPC's order; the staging
  (MCP) and commit paths share it, and the RPC stays the authority.

  `amount` is the stated share of the voucher that is this invoice's, in the invoice's currency; omitted, what the voucher
  has left must fit inside the invoice's remainder."""
  # A stated share is a positive amount to the öre, judged first as in the RPC.
  stated_amount = None if amount is None else round_ore_double(to_double(amount))
  if stated_amount is not None and not (math.isfinite(stated_amount) and stated_amount > 0):
    return _refused("LINK_VOUCHER_AMOUNT_INVALID", {"amount": amount})

  remaining_amount = stored_remaining(invoice)
  if remaining_amount <= AMOUNT_TOLERANCE:
    return _refused("LINK_VOUCHER_INVOICE_FULLY_PAID")

  invoice_id = str(invoice["id"])
  settlement = await resolve_invoice_settlement_side(session, company_id, invoice_id)

  voucher = await read_voucher(session, company_id, journal_entry_id)
  if voucher is None:
    return _refused("LINK_VOUCHER_VOUCHER_NOT_FOUND")
  if voucher["status"] != "posted":
    return _refused("LINK_VOUCHER_NOT_POSTED", {"status": voucher["status"]})
  if (voucher["source_type"] or "") in EXCLUDED_SOURCE_TYPES:
    return _refused("LINK_VOUCHER_NO_AR_CREDIT", {"source_type": voucher["source_type"]})

  lines = await read_voucher_lines(session, journal_entry_id)
  if not lines:
    return _refused("LINK_VOUCHER_NO_AR_CREDIT")

  # The label guard below still compares the RAW invoice currency, so a NULL row is rejected exactly as before.
  currency = invoice.get("currency")
  invoice_currency = document_currency(currency)
  side_total = 0.0
  line_currency: str | None = None
  # A matched-side line with no amount in the invoice's currency fails CLOSED, unless the whole matched side is genuinely
  # SEK-booked: then the fallback below is the RPC's FX residual settlement gate.
  unconvertible: tuple[str | None] | None = None
  side_lines: list[dict[str, Any]] = []
  for line in lines:
    if not settles_on_account(settlement, line["account_number"]):
      continue
    raw_side = number(line["debit_amount"] if settlement.entry_side == "debit" else line["credit_amount"])
    if raw_side > 0:
      side_lines.append({"currency": line["currency"], "amount_in_currency": line["amount_in_currency"], "sideSek": raw_side})
    matched = ledger_line_side_amount_in(line, invoice_currency, settlement.entry_side)
    if matched is None:
      if raw_side > 0 and unconvertible is None:
        unconvertible = (line["currency"],)
      continue
    if matched <= 0:
      continue
    side_total += float(matched)
    if not line_currency:
      line_currency = line["currency"]
  side_total = round_ore_double(side_total)

  if unconvertible is not None:
    mismatch = {"invoice_currency": currency, "line_currency": unconvertible[0]}
    if stated_amount is not None:
      # The fallback reads a kronor voucher as the settlement of the invoice's WHOLE remainder and the RPC books the
      # kursdifferens from that; the kronor behind a part of it are not in the books, so a share would book a
      # kursdifferens on a guess. Answered before the fallback, as in the RPC.
      return _refused("LINK_VOUCHER_CURRENCY_MISMATCH", {**mismatch, "reason": "amount_needs_invoice_currency"})
    fallback = sek_booked_settlement(side_lines, invoice_currency, invoice.get("exchange_rate"), remaining_amount)
    if not fallback["eligible"]:
      if fallback["reason"] == "fx_deviation_too_large":
        mismatch |= {"reason": "fx_deviation_too_large", "expected_sek": fallback["bookedSek"], "voucher_sek": fallback["sekTotal"]}
      return _refused("LINK_VOUCHER_CURRENCY_MISMATCH", mismatch)
    # Full-remaining settlement, exactly as the RPC computes it (line_currency is None here, no readable line).
    side_total = round_ore_double(remaining_amount)

  if side_total <= 0:
    return _refused("LINK_VOUCHER_NO_AR_CREDIT")

  if settlement.side == "bank_debit" and not voucher_books_sale(lines, []):
    try:
      async with session.begin_nested():
        line_accounts = await invoice_line_posting_accounts(session, invoice_id)
    except DBAPIError as e:
      return _refused("LINK_VOUCHER_DB_ERROR", {"reason": pg_error_message(e)})
    if not voucher_books_sale(lines, line_accounts):
      return _refused("LINK_VOUCHER_NO_SALE")

  # Label guard: a counterparty discriminator, not a unit check (voucher_matching_shared's scorer).
  effective = line_currency if line_currency is not None else currency
  if effective != currency:
    return _refused("LINK_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": currency, "line_currency": effective})

  # Capacity of the settlement side: rows for OTHER invoices have used part of it; this invoice's own row is the
  # already-linked guard's.
  side_key = settlement.side
  uses = await _voucher_payment_uses(session, company_id, [str(voucher["id"])])
  other_rows = [r for r in uses.get(str(voucher["id"]), []) if r["invoice_id"] != invoice_id]
  if unconvertible is not None and other_rows:
    return _refused("LINK_VOUCHER_FULLY_ALLOCATED", {"linked_rows": len(other_rows)})
  if uses_another_currency(other_rows, invoice_currency):
    return _refused("LINK_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": currency, "reason": "voucher_settles_other_currency"})
  used = used_amount(other_rows)
  if side_total - used <= AMOUNT_TOLERANCE:
    return _refused("LINK_VOUCHER_FULLY_ALLOCATED", {side_key: side_total, "already_linked": used})
  left = round_ore_double(side_total - used)

  # A SEK invoice whose own verifikat booked the öresavrundning (1510 at the rounded "Att betala", the öre on 3740) is
  # settled in full by a voucher that has exactly what 151x carries for it left: with no share, or a share of the whole
  # remainder or of what 151x carries. A voucher with more or less left is judged on the remainder.
  remaining = round_ore_double(remaining_amount)
  receivable = (
    await _booked_ore_receivable(session, company_id, invoice)
    if settlement.side == "ar_credit" and unconvertible is None and is_kronor_currency(currency)
    else None
  )
  clears_carried = (
    receivable is not None
    and abs(left - receivable) <= AMOUNT_TOLERANCE
    and (stated_amount is None or abs(stated_amount - remaining) <= AMOUNT_TOLERANCE or abs(stated_amount - receivable) <= AMOUNT_TOLERANCE)
  )

  if clears_carried:
    pass
  elif stated_amount is None:
    if left > remaining_amount + AMOUNT_TOLERANCE:
      return _refused("LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"ar_credit": left, "remaining": remaining})
  elif stated_amount > remaining_amount + AMOUNT_TOLERANCE:
    return _refused("LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"amount": stated_amount, "remaining": remaining})
  elif stated_amount > left + AMOUNT_TOLERANCE:
    return _refused("LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", {"amount": stated_amount, "available": left, side_key: side_total, "already_linked": used})

  if await _already_linked(session, company_id, invoice_id, journal_entry_id):
    return _refused("LINK_VOUCHER_ALREADY_LINKED")

  # A settlement in full on what 151x carries pays the whole remainder and takes all the voucher has left.
  payment_amount = remaining if clears_carried else min(stated_amount if stated_amount is not None else left, left, remaining)
  cleared = left if clears_carried else payment_amount
  remaining_after = max(0, round_ore_double(remaining_amount - payment_amount))
  return ValidateResult(
    ok=True,
    ar_credit_amount=left,
    ar_line_currency=line_currency,
    voucher=voucher,
    remaining_after=remaining_after,
    is_fully_paid=remaining_after <= AMOUNT_TOLERANCE,
    payment_amount=payment_amount,
    voucher_remaining_after=round_ore_double(left - cleared),
  )


async def _already_linked(session: AsyncSession, company_id: Any, invoice_id: str, journal_entry_id: str) -> bool:
  try:
    async with session.begin_nested():
      existing = await session.execute(
        text("""
          SELECT id FROM invoice_payments
           WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND journal_entry_id = CAST(:je AS uuid) LIMIT 1
        """),
        {"c": str(company_id), "i": invoice_id, "je": journal_entry_id},
      )
      return existing.first() is not None
  except DBAPIError:
    return False


async def _booked_ore_receivable(session: AsyncSession, company_id: Any, invoice: Mapping[str, Any]) -> float | None:
  """What 151x carries for a SEK invoice whose issue verifikat booked the öresavrundning (carried_sek_of answers it only
  then), else None. A failed read answers None: the link is judged on the remainder, and the RPC reads the ledger itself."""
  try:
    async with session.begin_nested():
      carried = await carried_sek_of(session, company_id, "customer", invoice)
  except DBAPIError as e:
    log.warning(
      "carried SEK read failed; the link is judged on the remainder", companyId=str(company_id), invoiceId=str(invoice["id"]), message=pg_error_message(e)
    )
    return None
  return None if carried is None else to_double(carried)


# ── the link_invoice_to_voucher RPC ──────────────────────────────────────────────────────────────────────────────

_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)
_MILLION = Decimal(1_000_000)
_HALF_ORE = Decimal("0.005")


def _r2(value: Decimal) -> Decimal:
  """`ROUND(x * 100) / 100` on numeric."""
  return (value * _HUNDRED).quantize(_ONE, rounding=ROUND_HALF_UP) / _HUNDRED


def _r6(value: Decimal) -> Decimal:
  return (value * _MILLION).quantize(_ONE, rounding=ROUND_HALF_UP) / _MILLION


def _fail(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  out: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    out["details"] = details
  return out


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  row = (await session.execute(text(sql), params)).mappings().first()
  return dict(row) if row is not None else None


async def _voucher_sale_lines(session: AsyncSession, journal_entry_id: str) -> Sequence[Mapping[str, Any]]:
  lines = await session.execute(
    text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid)"), {"je": journal_entry_id}
  )
  return lines.mappings().all()


async def link_invoice_to_voucher_rpc(
  session: AsyncSession,
  invoice_id: UUID | str,
  journal_entry_id: UUID | str,
  user_id: UUID | str | None,
  company_id: UUID | str,
  notes: str | None = None,
  amount: Any = None,
  *,
  event_ids: Iterable[UUID | str | None] | None = None,
  event_mode: str | None = None,
) -> dict[str, Any]:
  """The RPC: settle the customer invoice against a posted voucher's settlement side and write the invoice_payments row, in
  one savepoint (a failure rolls back everything it wrote). `amount` is this invoice's stated share of the voucher;
  `event_ids` the posting port's business events, linked to the kursdifferens verifikat before its number is drawn."""
  async with session.begin_nested():
    return await _link_invoice_to_voucher(
      session, str(invoice_id), str(journal_entry_id), user_id, str(company_id), notes, amount, _DraftEvents(event_ids, event_mode)
    )


@dataclass(frozen=True, slots=True)
class _DraftEvents:
  ids: Iterable[UUID | str | None] | None
  mode: str | None


def _has_ore(value: Decimal) -> bool:
  return value != value.to_integral_value(rounding=ROUND_DOWN)


async def _link_invoice_to_voucher(
  session: AsyncSession, invoice_id: str, journal_entry_id: str, user_id: Any, company: str, notes: str | None, amount: Any, events: _DraftEvents
) -> dict[str, Any]:
  acting_user = str(user_id) if user_id is not None else None
  ctx = current_db_context(session)
  # 0. Tenant guard: a signed-in caller may only act on its own companies, and is the payment row's user.
  if ctx is not None and ctx.user_id is not None:
    member = await _one(
      session, "SELECT 1 AS one FROM company_members WHERE user_id = CAST(:u AS uuid) AND company_id = CAST(:c AS uuid)", {"u": str(ctx.user_id), "c": company}
    )
    if member is None:
      return _fail("LINK_VOUCHER_INVOICE_NOT_FOUND")
    acting_user = str(ctx.user_id)

  if notes is not None and len(notes) > 2000:
    return _fail("LINK_VOUCHER_NOTES_TOO_LONG", {"max_length": 2000, "length": len(notes)})

  # A stated share is positive to the öre. Refused before any lock is taken.
  stated: Decimal | None = None
  if amount is not None:
    stated = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    if stated.is_finite():
      stated = _r2(stated)
    if stated.is_nan() or stated <= 0:
      return _fail("LINK_VOUCHER_AMOUNT_INVALID", {"amount": amount})

  # 1. Lock the invoice for the transaction.
  await session.execute(text("SELECT public.lock_cash_account_company(CAST(:c AS uuid))"), {"c": company})
  invoice = await _one(
    session, "SELECT * FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE", {"i": invoice_id, "c": company}
  )
  if invoice is None:
    return _fail("LINK_VOUCHER_INVOICE_NOT_FOUND")
  if invoice["status"] not in ("sent", "overdue", "partially_paid"):
    return _fail("LINK_VOUCHER_INVOICE_FULLY_PAID", {"status": invoice["status"]})

  remaining: Decimal = invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"] - (invoice["paid_amount"] or _ZERO)
  if remaining <= _HALF_ORE:
    return _fail("LINK_VOUCHER_INVOICE_FULLY_PAID")

  # 2. Resolve the voucher.
  voucher = await _one(
    session, "SELECT * FROM journal_entries WHERE id = CAST(:je AS uuid) AND company_id = CAST(:c AS uuid)", {"je": journal_entry_id, "c": company}
  )
  if voucher is None:
    return _fail("LINK_VOUCHER_VOUCHER_NOT_FOUND")
  if voucher["status"] != "posted":
    return _fail("LINK_VOUCHER_NOT_POSTED", {"status": voucher["status"]})
  if voucher["source_type"] in ("opening_balance", "storno"):
    return _fail("LINK_VOUCHER_NO_AR_CREDIT", {"source_type": voucher["source_type"]})

  # 3. The matched amount, expressed in the invoice's currency, on the side the invoice's own booking names.
  settlement = await invoice_settlement_side(session, invoice_id, company) or AR_CREDIT_SIDE
  invoice_currency = invoice["currency"] or "SEK"
  side = "debit_amount" if settlement.entry_side == "debit" else "credit_amount"
  side_lines = f"l.journal_entry_id = CAST(:je AS uuid) AND (l.account_number LIKE :prefix OR l.account_number = ANY(CAST(:also AS text[]))) AND l.{side} > 0"
  side_params = {"je": journal_entry_id, "prefix": f"{settlement.account_prefix}%", "also": list(SETTLEMENT_ACCOUNTS_BEYOND_PREFIX[settlement.side])}

  fx_fallback = False
  fx_settled = False
  fx_diff = _ZERO
  sek_side_total = _ZERO
  payment_rate: Decimal | None = None
  if invoice_currency == "SEK":
    agg = await _one(
      session, f"SELECT COALESCE(SUM(l.{side}), 0) AS total, MAX(l.currency) AS currency FROM journal_entry_lines l WHERE {side_lines}", side_params
    )
    assert agg is not None
    ar_credit_total: Decimal = agg["total"]
    line_currency = agg["currency"]
  else:
    agg = await _one(
      session,
      f"""
        SELECT
          COALESCE(SUM(ABS(l.amount_in_currency)) FILTER (WHERE l.currency = :cur AND l.amount_in_currency IS NOT NULL), 0) AS ar_total,
          MAX(l.currency) FILTER (WHERE l.currency = :cur AND l.amount_in_currency IS NOT NULL) AS line_currency,
          COUNT(*) FILTER (WHERE l.currency IS DISTINCT FROM :cur OR l.amount_in_currency IS NULL) AS unreadable_count,
          MIN(l.currency) FILTER (WHERE l.currency IS DISTINCT FROM :cur OR l.amount_in_currency IS NULL) AS unreadable_currency,
          COUNT(*) FILTER (WHERE l.currency = :cur AND l.amount_in_currency IS NOT NULL) AS readable_count,
          COALESCE(SUM(l.{side}) FILTER (WHERE COALESCE(l.currency, 'SEK') = 'SEK'), 0)
            AS sek_side_total,
          COUNT(*) FILTER (WHERE (l.currency IS DISTINCT FROM :cur OR l.amount_in_currency IS NULL) AND COALESCE(l.currency, 'SEK') <> 'SEK')
            AS foreign_label_count
        FROM journal_entry_lines l
        WHERE {side_lines}
      """,
      {**side_params, "cur": invoice_currency},
    )
    assert agg is not None
    ar_credit_total = agg["ar_total"]
    line_currency = agg["line_currency"]
    sek_side_total = agg["sek_side_total"]
    if (agg["unreadable_count"] or 0) > 0:
      mismatch = {"invoice_currency": invoice["currency"], "line_currency": agg["unreadable_currency"]}
      if stated is not None:
        # The kronor behind a part of the remainder are not in the books: a share would book a kursdifferens on a guess.
        return _fail("LINK_VOUCHER_CURRENCY_MISMATCH", {**mismatch, "reason": "amount_needs_invoice_currency"})
      rate = invoice["exchange_rate"]
      if (
        (agg["readable_count"] or 0) == 0 and (agg["foreign_label_count"] or 0) == 0 and sek_side_total > 0 and rate is not None and rate > 0 and rate < 100000
      ):
        sek_side_total = _r2(sek_side_total)
        booked_sek = _r2(remaining * rate)
        # The 10 % band: outside it the voucher is the wrong voucher, not an FX difference.
        if abs(sek_side_total - booked_sek) > booked_sek * Decimal("0.10"):
          return _fail(
            "LINK_VOUCHER_CURRENCY_MISMATCH",
            {**mismatch, "reason": "fx_deviation_too_large", "expected_sek": booked_sek, "voucher_sek": sek_side_total},
          )
        fx_fallback = True
        # Only the receivable side has a balance for a kursdifferens to arise against.
        fx_settled = settlement.side == "ar_credit"
        fx_diff = _r2(booked_sek - sek_side_total)
        ar_credit_total = _r2(remaining)
        payment_rate = _r6(sek_side_total / remaining)
      else:
        return _fail("LINK_VOUCHER_CURRENCY_MISMATCH", mismatch)

  ar_credit_total = _r2(ar_credit_total)
  if ar_credit_total <= 0:
    return _fail("LINK_VOUCHER_NO_AR_CREDIT")

  # On the bank_debit side the voucher must book this invoice's sale or receivable, never a private withdrawal or an
  # owner's deposit that happens to fit (#146).
  if settlement.side == "bank_debit" and not voucher_books_sale(
    await _voucher_sale_lines(session, journal_entry_id), await invoice_line_posting_accounts(session, invoice_id)
  ):
    return _fail("LINK_VOUCHER_NO_SALE")

  # Label guard (a counterparty discriminator), on the resolved currency.
  if (line_currency if line_currency is not None else invoice_currency) != invoice_currency:
    return _fail("LINK_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": invoice["currency"], "line_currency": line_currency})

  # Capacity: what the settlement side has left after the rows that already point at this voucher for OTHER invoices. This
  # invoice's own row is the already-linked guard's.
  used_row = await _one(
    session,
    """
      SELECT COALESCE(SUM(p.amount) FILTER (WHERE COALESCE(p.currency, 'SEK') = :cur), 0) AS used,
             COUNT(*) FILTER (WHERE COALESCE(p.currency, 'SEK') <> :cur) AS used_other_currency,
             COUNT(*) AS used_rows
        FROM invoice_payments p
       WHERE p.company_id = CAST(:c AS uuid) AND p.journal_entry_id = CAST(:je AS uuid) AND p.invoice_id <> CAST(:i AS uuid)
    """,
    {"cur": invoice_currency, "c": company, "je": journal_entry_id, "i": invoice_id},
  )
  assert used_row is not None
  if fx_fallback and used_row["used_rows"] > 0:
    return _fail("LINK_VOUCHER_FULLY_ALLOCATED", {"linked_rows": used_row["used_rows"]})
  if used_row["used_other_currency"] > 0:
    return _fail("LINK_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": invoice["currency"], "reason": "voucher_settles_other_currency"})
  used = _r2(used_row["used"])
  if ar_credit_total - used <= _HALF_ORE:
    return _fail("LINK_VOUCHER_FULLY_ALLOCATED", {settlement.side: ar_credit_total, "already_linked": used})
  left = _r2(ar_credit_total - used)

  # The öresavrundning the invoice's own verifikat already booked (1510 at the rounded "Att betala", the öre on 3740): the
  # voucher that has exactly what 151x carries left is the payment of the whole remainder. Read only for a SEK invoice on
  # its 151x side with öre in its remainder or its total.
  owed = _r2(remaining)
  clears_carried = False
  if invoice_currency == "SEK" and settlement.side == "ar_credit" and (_has_ore(owed) or _has_ore(_r2(invoice["total"] or _ZERO))):
    carried = await document_carried_sek(session, UUID(company), "customer", UUID(invoice_id))
    booked_ore = ore_settlement_residual(owed, carried["sek"]) if carried["ok"] else _ZERO
    receivable = _r2(owed - booked_ore)
    clears_carried = (
      booked_ore != 0 and abs(left - receivable) <= _HALF_ORE and (stated is None or abs(stated - owed) <= _HALF_ORE or abs(stated - receivable) <= _HALF_ORE)
    )

  if clears_carried:
    pass
  elif stated is None:
    # Nothing is split on a guess: what the voucher has left must fit inside the invoice's remainder.
    if left > remaining + _HALF_ORE:
      return _fail("LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"ar_credit": left, "remaining": owed})
  elif stated > remaining + _HALF_ORE:
    return _fail("LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"amount": stated, "remaining": owed})
  elif stated > left + _HALF_ORE:
    return _fail("LINK_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", {"amount": stated, "available": left, settlement.side: ar_credit_total, "already_linked": used})

  # 4. Re-link of the same voucher to the same invoice.
  dup = await _one(
    session,
    "SELECT 1 AS one FROM invoice_payments WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND journal_entry_id = CAST(:je AS uuid)",
    {"c": company, "i": invoice_id, "je": journal_entry_id},
  )
  if dup is not None:
    return _fail("LINK_VOUCHER_ALREADY_LINKED")

  # 4b. The FX residual as its own verifikat, after every guard.
  fx_entry_id: str | None = None
  fx_voucher_number: int | None = None
  if fx_settled and abs(fx_diff) > _HALF_ORE:
    fx_account_row = await _one(
      session,
      """
        SELECT l.account_number FROM journal_entry_lines l
         WHERE l.journal_entry_id = CAST(:je AS uuid) AND l.account_number LIKE :prefix AND l.credit_amount > 0
         ORDER BY l.credit_amount DESC, l.account_number ASC LIMIT 1
      """,
      {"je": journal_entry_id, "prefix": f"{settlement.account_prefix}%"},
    )
    fx_account = fx_account_row["account_number"] if fx_account_row else None
    period = await _one(
      session,
      """
        SELECT fp.id, fp.is_closed, fp.locked_at FROM fiscal_periods fp
         WHERE fp.company_id = CAST(:c AS uuid) AND CAST(:d AS date) BETWEEN fp.period_start AND fp.period_end
         ORDER BY fp.period_start DESC LIMIT 1
      """,
      {"c": company, "d": voucher["entry_date"]},
    )
    if period is None:
      return _fail(
        "LINK_VOUCHER_CURRENCY_MISMATCH",
        {"invoice_currency": invoice["currency"], "reason": "fx_residual_no_fiscal_period", "entry_date": voucher["entry_date"]},
      )
    if period["is_closed"] or period["locked_at"] is not None:
      return _fail(
        "LINK_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": invoice["currency"], "reason": "fx_residual_period_locked", "fiscal_period_id": period["id"]}
      )

    number_short = (invoice["invoice_number"] or "")[:32]
    doc_dims = coerce_dimensions_bag(invoice["default_dimensions"]) or {}
    ar_text = f"Faktura {number_short} ({invoice_currency})"

    def line(account: str | None, debit: Decimal, credit: Decimal, description: str) -> dict[str, Any]:
      return {
        "account_number": account,
        "debit_amount": debit,
        "credit_amount": credit,
        "currency": "SEK",
        "line_description": description,
        "dimensions": doc_dims,
      }

    if fx_diff > 0:
      # Settled below booked value: loss. Dr 7960 / Cr AR.
      lines = [line("7960", fx_diff, _ZERO, f"Valutakursförlust {number_short}"), line(fx_account, _ZERO, fx_diff, ar_text)]
    else:
      # Settled above booked value: gain. Dr AR / Cr 3960.
      lines = [line(fx_account, abs(fx_diff), _ZERO, ar_text), line("3960", _ZERO, abs(fx_diff), f"Valutakursvinst {number_short}")]
    entry_actor = acting_user or str(invoice["user_id"])
    draft = await engine.create_draft_entry(
      session,
      company,
      entry_actor,
      {
        "fiscal_period_id": str(period["id"]),
        "entry_date": iso_date(voucher["entry_date"]),
        "description": f"Valutakursdifferens faktura {number_short}",
        "source_type": "invoice_paid",
        "voucher_series": "A",
        "lines": lines,
      },
      # The SQL inserted the invoice's stored bag (coerced) without registry validation.
      replay_dimensions=True,
    )
    fx_entry_id = str(draft["id"])
    await link_business_events_to_draft(session, company, fx_entry_id, events.ids, "produced", events.mode)
    committed = await engine.commit_entry(session, company, entry_actor, fx_entry_id, function_commit=True)
    fx_voucher_number = committed["voucher_number"]

  # 5. The advance.
  # A settlement in full on what 151x carries pays the whole remainder and takes all the voucher has left; its payment row
  # then differs from the 151x credit by the öre the issue verifikat booked.
  payment_amount = owed if clears_carried else min(stated if stated is not None else left, left, owed)
  cleared = left if clears_carried else payment_amount
  new_remaining = max(_ZERO, _r2(remaining - payment_amount))
  new_paid = _r2((invoice["paid_amount"] or _ZERO) + payment_amount)
  is_fully_paid = new_remaining <= _HALF_ORE
  new_status = "paid" if is_fully_paid else "partially_paid"

  # 6. Both writes.
  entry_date: date = voucher["entry_date"]
  paid_at = datetime.combine(entry_date, time(12), tzinfo=UTC) if is_fully_paid else invoice["paid_at"]
  await session.execute(
    text("""
      UPDATE invoices SET status = :s, paid_at = :pa, paid_amount = :paid, remaining_amount = :rem, updated_at = now()
       WHERE id = CAST(:i AS uuid)
    """),
    {"s": new_status, "pa": paid_at, "paid": new_paid, "rem": new_remaining, "i": invoice_id},
  )
  link_basis = await commit_actor_link_basis(session, "user_confirmed")
  payment_id = (
    await session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, exchange_rate, payment_exchange_rate,
                                      journal_entry_id, transaction_id, notes, link_basis, link_evidence)
        VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:i AS uuid), :d, :amount, :cur, :rate, :prate, CAST(:je AS uuid), NULL, :notes, :basis, NULL)
        RETURNING id
      """),
      {
        "u": acting_user,
        "c": company,
        "i": invoice_id,
        "d": entry_date,
        "amount": payment_amount,
        "cur": invoice_currency,
        "rate": invoice["exchange_rate"],
        "prate": payment_rate,
        "je": journal_entry_id,
        "notes": notes,
        "basis": link_basis,
      },
    )
  ).scalar_one()

  return {
    "ok": True,
    "payment_id": str(payment_id),
    "invoice_status": new_status,
    "paid_amount": new_paid,
    "remaining_amount": new_remaining,
    "payment_amount": payment_amount,
    "journal_entry_id": journal_entry_id,
    "currency": invoice_currency,
    "payment_date": entry_date.isoformat(),
    "voucher_remaining": _r2(left - cleared),
    "fx_settled_sek": sek_side_total if fx_settled else None,
    "fx_residual_sek": fx_diff if fx_settled else None,
    "fx_journal_entry_id": fx_entry_id,
    "fx_voucher_number": fx_voucher_number,
  }


# ── linkInvoiceToVoucher (the TS wrapper) ────────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class LinkOutcome:
  ok: bool
  code: str | None = None
  details: dict[str, Any] | None = None
  result: dict[str, Any] | None = None


async def _book_sale_before_link(session: AsyncSession, user_id: Any, company_id: Any, invoice_id: str, journal_entry_id: str, amount: Any) -> LinkOutcome:
  """The sale-first step of a voucher link: when the invoice must be booked first, validates the link (the RPC re-checks
  it) and runs the Bokför step, so neither refusal leaves the sale booked; a no-op otherwise, with no read beyond the
  company setting. `result` carries journalEntryId, the sale verifikat booked here or None."""
  ctx = SaleFirstContext(session=session, company_id=company_id, user_id=user_id, log=log)
  plan = await plan_sale_before_settlement_by_id(ctx, invoice_id)
  if not plan.ok:
    return LinkOutcome(ok=False, code=sale_first_refusal_code(plan), details=plan.details)
  nothing_booked = LinkOutcome(ok=True, result={"journalEntryId": None})
  if not plan.required:
    return nothing_booked

  try:
    async with session.begin_nested():
      invoice = await _one(
        session,
        """
          SELECT i.id, i.invoice_number, i.status, i.document_type, i.credited_invoice_id, i.currency, i.total, i.paid_amount, i.remaining_amount,
                 i.due_date, i.paid_at, i.exchange_rate, i.journal_entry_id, i.customer_id
            FROM invoices i WHERE i.id = CAST(:i AS uuid) AND i.company_id = CAST(:c AS uuid)
        """,
        {"i": invoice_id, "c": str(company_id)},
      )
  except DBAPIError as e:
    return LinkOutcome(ok=False, code="LINK_VOUCHER_DB_ERROR", details={"reason": pg_error_message(e)})
  # A missing invoice is the RPC's own refusal (LINK_VOUCHER_INVOICE_NOT_FOUND).
  if invoice is None:
    return nothing_booked

  validation = await validate_voucher_for_invoice_link(session, company_id, invoice, journal_entry_id, amount)
  if not validation.ok:
    return LinkOutcome(ok=False, code=validation.code, details=validation.details)

  booked = await book_sale_before_settlement(ctx, plan)
  if not booked.ok:
    return LinkOutcome(ok=False, code=sale_first_refusal_code(booked), details=booked.details)
  return LinkOutcome(ok=True, result={"journalEntryId": booked.journal_entry_id if booked.booked_here else None})


async def link_invoice_to_voucher(
  session: AsyncSession, user_id: Any, company_id: Any, *, invoice_id: str, journal_entry_id: str, notes: str | None = None, amount: Any = None
) -> LinkOutcome:
  """Atomically link an existing posted verifikat to an invoice (the RPC), emit invoice.paid when the link settles it in
  full, anchor the invoice PDF as underlag, release a reserve the payment made unnecessary, auto-reconcile the bank row and
  retire stale suggestions. A deferring company's unbooked invoice gets its sale booked first, so the linked voucher's 151x
  credit clears a receivable the ledger carries.

  `amount` is the share of the voucher that is this invoice's, in the invoice's currency, when it settles several.
  `result` carries paymentId, invoiceStatus, paidAmount, remainingAmount, paymentAmount, journalEntryId,
  reconciledTransactionId, saleJournalEntryId (the sale this link booked first, else None) and voucherRemaining."""
  sale = await _book_sale_before_link(session, user_id, company_id, invoice_id, journal_entry_id, amount)
  if not sale.ok:
    return sale

  # A foreign-currency invoice can get a kursdifferens verifikat from the RPC, so its payment event is recorded first and
  # the RPC links it to that draft before the number is drawn. Off: nothing is read or built.
  try:
    business_events = await posting_port.record_events_for_sql(
      session,
      company_id,
      events=lambda: voucher_link_events(session, company_id, side="customer", invoice_id=invoice_id, journal_entry_id=journal_entry_id, amount=amount),
    )
  except PortStub:
    raise
  except Exception as e:
    # strict: an event that could not be recorded stops the link before any number.
    reason = pg_error_message(e) if isinstance(e, DBAPIError) else str(e)
    log.error("link_invoice_to_voucher business event not recorded (strict)", companyId=str(company_id), invoiceId=invoice_id, error=reason)
    return LinkOutcome(ok=False, code="LINK_VOUCHER_DB_ERROR", details={"reason": reason})

  link: dict[str, Any] = {"invoice_id": invoice_id, "journal_entry_id": journal_entry_id, "notes": notes, "amount": amount}
  if business_events is not None:
    link["business_events"] = business_events
  try:
    async with session.begin_nested():
      rpc = await posting_port.commit_sql_posting(session, company_id, user_id, fn="link_invoice_to_voucher", args=[link])
  except (DBAPIError, BookkeepingDatabaseError) as e:
    message = pg_error_message(e) if isinstance(e, DBAPIError) else str(e)
    log.error(
      "link_invoice_to_voucher RPC error",
      companyId=str(company_id),
      userId=str(user_id),
      invoiceId=invoice_id,
      journalEntryId=journal_entry_id,
      message=message,
    )
    return LinkOutcome(ok=False, code="LINK_VOUCHER_DB_ERROR", details={"reason": message})
  if not rpc:
    return LinkOutcome(ok=False, code="LINK_VOUCHER_DB_ERROR", details={"reason": "empty RPC response"})
  if not rpc.get("ok"):
    return LinkOutcome(ok=False, code=rpc["code"], details=rpc.get("details"))
  # The payment row waits in the collections forwarding outbox when the invoice is under collection.
  schedule_collection_forward_drain(company_id)

  try:
    async with session.begin_nested():
      invoice = await _one(
        session,
        """
          SELECT i.*, to_jsonb(c.*) AS customer FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
           WHERE i.id = CAST(:i AS uuid) AND i.company_id = CAST(:c AS uuid)
        """,
        {"i": invoice_id, "c": str(company_id)},
      )
  except DBAPIError:
    invoice = None
  if invoice is not None:
    await emit_invoice_paid_if_settled(
      session,
      {
        "newStatus": rpc["invoice_status"],
        "invoice": invoice,
        "paymentAmount": rpc["payment_amount"],
        "paymentDate": rpc["payment_date"],
        "userId": str(user_id),
        "companyId": str(company_id),
      },
    )

  await anchor_customer_invoice_document(session, company_id, invoice_id, str(user_id))
  await release_doubtful_reserve_after_change(session, company_id, user_id, {"invoiceId": invoice_id, "entryDate": rpc["payment_date"], "trigger": "payment"})

  reconciled_transaction_id: str | None = None
  try:
    async with session.begin_nested():
      recon = await auto_reconcile_transaction_for_linked_voucher(session, company_id, user_id, journal_entry_id, invoice_id=invoice_id)
    reconciled_transaction_id = (recon or {}).get("linkedTransactionId")
  except Exception as err:
    log.warning(
      "auto-reconcile of bank transaction after voucher link failed (non-blocking)",
      companyId=str(company_id),
      invoiceId=invoice_id,
      journalEntryId=journal_entry_id,
      reason=str(err),
    )

  if rpc["invoice_status"] == "paid":
    await clear_settled_invoice_suggestions(session, company_id, "invoice", invoice_id)

  return LinkOutcome(
    ok=True,
    result={
      "paymentId": rpc["payment_id"],
      "invoiceStatus": rpc["invoice_status"],
      "paidAmount": rpc["paid_amount"],
      "remainingAmount": rpc["remaining_amount"],
      "paymentAmount": rpc["payment_amount"],
      "journalEntryId": journal_entry_id,
      "reconciledTransactionId": reconciled_transaction_id,
      "saleJournalEntryId": (sale.result or {})["journalEntryId"],
      "voucherRemaining": rpc.get("voucher_remaining"),
    },
  )
