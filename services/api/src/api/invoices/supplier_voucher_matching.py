# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/supplier-voucher-matching.ts at f55bc8614 (invoicing.api.13; at head by invoicing.delta.12): link an
existing posted verifikat to a supplier invoice as its payment row.

Used when the GL already contains the verifikat that paid the invoice (an SIE-imported payment voucher, a manual bank
transfer voucher, a bank row booked before the invoice was registered). No journal entry is created: only a
supplier_invoice_payments row pointing at the existing entry, and the invoice's paid/remaining/status advance. WHICH line
settles the invoice comes from supplier_settlement_side: the 244x debit, or, for a kontantmetod invoice with no
registration verifikat, the 19xx credit (issue #2854) or the owner's private funds on a verifikat that books a purchase
(2018, 2893; crm#1817).

ONE VERIFIKAT MAY PAY SEVERAL DEBTS (GitHub issue 3490). Some of them may have no invoice here at all (a company that came
in by SIE carries them in the 2440 opening balance). What a voucher can settle is therefore its settlement side less the
payment rows that already point at it for other invoices, on both sides, and a link may state `amount`: this invoice's share
of it, in the invoice's currency, bounded by the invoice's remainder and by what the voucher has left. Without a stated
share nothing is split on a guess: what the voucher has left must fit inside the invoice's remainder
(LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING otherwise).
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.ledger_line_amount import document_currency, ledger_line_side_amount_in
from api.bookkeeping.link_basis import ScopeFreeLinkBasis
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.supplier_invoice_underlag import anchor_supplier_invoice_document
from api.common.port_stub import PortStub
from api.invoices.clear_settled import clear_settled_invoice_suggestions
from api.invoices.paid_events import emit_supplier_invoice_paid_if_settled
from api.invoices.sek_booked_settlement import sek_booked_settlement
from api.invoices.supplier_settlement_side import (
  SUPPLIER_SETTLEMENT_ACCOUNTS_BEYOND_PREFIX,
  SupplierSettlementSide,
  SupplierSettlementSideName,
  resolve_supplier_settlement_side,
  settles_on_account,
  supplier_invoice_line_posting_accounts,
  voucher_books_purchase,
  vouchers_booking_purchase,
)
from api.invoices.voucher_label import VoucherNumber
from api.invoices.voucher_matching import LinkOutcome
from api.invoices.voucher_matching_shared import (
  AMOUNT_TOLERANCE,
  DEFAULT_DATE_WINDOW_DAYS,
  EXCLUDED_SOURCE_TYPES,
  SettlementSearchSide,
  VoucherReference,
  VoucherScoreContext,
  VoucherShareFields,
  collect_settlement_vouchers,
  iso_date,
  locked_period_ids,
  number,
  rank_voucher_candidates,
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
from api.supplier_invoices import registration_first
from api.transactions.payments import signed_payment

log = structlog.get_logger("supplier-voucher-matching")

# Ids per IN list when reading the payment rows of candidate vouchers.
PAYMENT_ROW_CHUNK = 100


class SupplierVoucherCandidate(VoucherShareFields):
  journal_entry_id: str
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str
  description: str
  ap_debit_amount: Any
  """What this voucher can settle, always positive, less what payment rows for other invoices have already used of it; in
  the INVOICE's currency (never the raw SEK ledger column)."""
  settlement_side: SupplierSettlementSideName
  currency: str
  ap_line_currency: str | None
  period_locked: bool
  """True when the voucher's period is closed or locked, and also when that state could not be read."""
  confidence: float
  match_reason: str


class _VoucherPaymentRow(TypedDict):
  journal_entry_id: str
  supplier_invoice_id: str
  amount: Any
  currency: str | None


async def _voucher_payment_rows(session: AsyncSession, company_id: Any, journal_entry_ids: Sequence[str]) -> list[_VoucherPaymentRow]:
  """Every payment row pointing at the given vouchers, whichever invoice it belongs to. A failed read is an empty
  chunk, as the TS's ignored `{ data }`."""
  rows: list[_VoucherPaymentRow] = []
  for i in range(0, len(journal_entry_ids), PAYMENT_ROW_CHUNK):
    try:
      async with session.begin_nested():
        found = await session.execute(
          text("""
            SELECT journal_entry_id::text AS journal_entry_id, supplier_invoice_id::text AS supplier_invoice_id, amount, currency
            FROM supplier_invoice_payments WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
          """),
          {"c": str(company_id), "ids": list(journal_entry_ids[i : i + PAYMENT_ROW_CHUNK])},
        )
        rows.extend(_VoucherPaymentRow(**r) for r in found.mappings())  # type: ignore[typeddict-item]
    except DBAPIError:
      continue
  return rows


async def _keep_owner_funds_of_purchases(session: AsyncSession, invoice_id: str, by_entry: dict[str, Any], log_context: Mapping[str, Any]) -> None:
  """A credit on the owner's private funds (2018, 2893) is a payment only on a verifikat that books a purchase, as the
  validator and the RPC judge it (voucher_books_purchase, crm#1817): never an owner's deposit or loan that happens to fit
  the amount. Only vouchers that carry such a credit are read; a 19xx credit counts as it always did. A failed read offers
  none of them."""
  on_owner_funds = [entry_id for entry_id, voucher in by_entry.items() if voucher.beyond_prefix is not None]
  if not on_owner_funds:
    return
  purchases: set[str] = set()
  try:
    async with session.begin_nested():
      purchases = await vouchers_booking_purchase(session, invoice_id, on_owner_funds)
  except DBAPIError as e:
    log.warning("purchase guard read failed; no owner-funds voucher candidates", **log_context, message=pg_error_message(e))
  for entry_id in on_owner_funds:
    if entry_id in purchases:
      continue
    # Not a purchase: only the 19xx part of the voucher settles. Through the SEK-booked fallback the parts are not told
    # apart, so it is not offered.
    voucher = by_entry[entry_id]
    bank_part = 0.0 if voucher.sek_booked is not None else round_ore_double(voucher.amount - voucher.beyond_prefix)
    if bank_part <= AMOUNT_TOLERANCE:
      del by_entry[entry_id]
    else:
      voucher.amount = bank_part


async def find_matching_vouchers_for_supplier_invoice(
  session: AsyncSession,
  company_id: Any,
  invoice: Mapping[str, Any],
  *,
  limit: int = 10,
  date_window_days: int | None = None,
  settlement_side: SupplierSettlementSide | None = None,
  include_shared: bool = False,
  voucher: VoucherNumber | None = None,
) -> list[SupplierVoucherCandidate]:
  """Posted journal entries that carry the invoice's settlement side and could plausibly be its payment, best first (the
  search and the scorer the customer side shares: api.invoices.voucher_matching_shared). `invoice` carries id,
  supplier_invoice_number, arrival_number, currency, exchange_rate, total, paid_amount, remaining_amount, due_date and
  `supplier` ({name}).

  `settlement_side` lets a caller that already resolved the side pass it in. `include_shared` also offers vouchers that have
  MORE left than the invoice needs and that nothing else ties to it: a payment of several debts, linkable with a stated
  share (`link_amount`); only the surfaces where a person picks set it. `voucher` reads only the voucher a person named by
  its number, at any date."""
  window = date_window_days if date_window_days is not None else DEFAULT_DATE_WINDOW_DAYS
  remaining_amount = stored_remaining(invoice)
  if remaining_amount <= AMOUNT_TOLERANCE:
    return []

  settlement = settlement_side or await resolve_supplier_settlement_side(session, company_id, invoice["id"])
  invoice_id = str(invoice["id"])
  log_context = {"companyId": str(company_id), "supplierInvoiceId": invoice_id}

  # A foreign invoice on the 244x side reads every AP debit in the window, whatever its label: a payment voucher that
  # carries its 2440 debit in SEK only settles it through the SEK-booked fallback (feedback seq 930807).
  by_entry = await collect_settlement_vouchers(
    session,
    company_id,
    invoice,
    remaining_amount,
    SettlementSearchSide(
      account_prefix=settlement.account_prefix,
      also_accounts=SUPPLIER_SETTLEMENT_ACCOUNTS_BEYOND_PREFIX[settlement.side],
      entry_side=settlement.entry_side,
      bank_side=settlement.side == "bank_credit",
    ),
    window_days=window,
    sek_booked_allowed=True,
    voucher=voucher,
    log=log,
    log_context=log_context,
  )
  await _keep_owner_funds_of_purchases(session, invoice_id, by_entry, log_context)
  if not by_entry:
    return []

  # Every payment row on a voucher counts, whichever invoice it belongs to, and the candidate is scored on what the voucher
  # has LEFT, as the RPC settles it: that keeps last month's payment of a recurring invoice off this month's, and lets one
  # verifikat pay several invoices without paying any of them twice.
  rows = await _voucher_payment_rows(session, company_id, list(by_entry))
  invoice_currency = document_currency(invoice.get("currency"))
  used_by_entry: dict[str, float] = {}
  for entry_id in list(by_entry):
    uses = [{"invoice_id": r["supplier_invoice_id"], "amount": r["amount"], "currency": r["currency"]} for r in rows if r["journal_entry_id"] == entry_id]
    capacity = voucher_capacity(by_entry[entry_id], uses, invoice_id, invoice_currency)  # type: ignore[arg-type]
    if capacity is None:
      del by_entry[entry_id]
      continue
    by_entry[entry_id].amount, used_by_entry[entry_id] = capacity
  if not by_entry:
    return []

  period_ids = list(dict.fromkeys(str(v.entry["fiscal_period_id"]) for v in by_entry.values()))
  locked_periods = await locked_period_ids(session, period_ids, log=log, log_context=log_context)

  supplier = invoice.get("supplier")
  context = VoucherScoreContext(
    currency=invoice.get("currency"),
    remaining_amount=remaining_amount,
    total=number(invoice.get("total")),
    due_date=iso_date(invoice["due_date"]),
    window_days=window,
    # The ankomstnummer is Accounted's own sequence (1, 2, 3, ...): no bank or source system writes it on a payment, so it
    # counts only when the amount corroborates it (desk crm#64).
    references=(
      VoucherReference("Fakturanummer", invoice.get("supplier_invoice_number"), counts_without_amount=True),
      VoucherReference("Ankomstnummer", invoice.get("arrival_number"), counts_without_amount=False),
    ),
    counterparty_name=supplier.get("name") if isinstance(supplier, Mapping) else None,
    counterparty_label="leverantörsnamn",
    include_shared=include_shared,
  )
  score = score_named_voucher_candidate if voucher is not None else score_voucher_candidate
  candidates: list[SupplierVoucherCandidate] = []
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
        "ap_debit_amount": round_ore_double(found.amount),
        "settlement_side": settlement.side,
        "currency": invoice.get("currency"),
        "ap_line_currency": found.line_currency,
        "period_locked": str(entry["fiscal_period_id"]) in locked_periods,
        "confidence": scored[0],
        "match_reason": sek_booked_reason(scored[1], found.sek_booked) if found.sek_booked is not None else scored[1],
        **voucher_share_fields(found.amount, used_by_entry[entry_id], remaining_amount, sek_booked=on_sek),
      }  # type: ignore[typeddict-item]
    )
  return rank_voucher_candidates(candidates, limit)


type SupplierVoucherLinkErrorCode = Literal[
  "LINK_SI_VOUCHER_INVOICE_NOT_FOUND",
  "LINK_SI_VOUCHER_VOUCHER_NOT_FOUND",
  "LINK_SI_VOUCHER_NOT_POSTED",
  "LINK_SI_VOUCHER_NO_AP_DEBIT",
  "LINK_SI_VOUCHER_NO_BANK_CREDIT",
  "LINK_SI_VOUCHER_FULLY_ALLOCATED",
  "LINK_SI_VOUCHER_CUTOFF_ALREADY_POSTED",
  "LINK_SI_VOUCHER_ALREADY_LINKED",
  "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING",
  "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
  "LINK_SI_VOUCHER_AMOUNT_INVALID",
  "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
  "LINK_SI_VOUCHER_INVOICE_FULLY_PAID",
  "LINK_SI_VOUCHER_DB_ERROR",
  "SI_BANK_PAYMENT_UNDER_WAY",
]


@dataclass(slots=True)
class ValidateSupplierVoucherResult:
  """`ok` True carries what the voucher settles (`ap_debit_amount`, on either side: see SupplierVoucherCandidate),
  the side it was read from, the settlement line's currency, the voucher and the payment math; False carries `code`
  and `details`."""

  ok: bool
  code: SupplierVoucherLinkErrorCode | None = None
  details: dict[str, Any] | None = None
  ap_debit_amount: float = 0.0
  settlement_side: SupplierSettlementSideName | None = None
  ap_line_currency: str | None = None
  voucher: Mapping[str, Any] | None = None
  remaining_after: float = 0.0
  is_fully_paid: bool = False
  payment_amount: float = 0.0
  voucher_remaining_after: float = 0.0
  """What the voucher has left after this link, in the invoice's currency: for other invoices, or for a debt with no
  invoice here."""


def _refused(code: SupplierVoucherLinkErrorCode, details: dict[str, Any] | None = None) -> ValidateSupplierVoucherResult:
  return ValidateSupplierVoucherResult(ok=False, code=code, details=details)


async def _signed_bank_payment(session: AsyncSession, company_id: Any, supplier_invoice_id: Any) -> dict[str, Any] | None:
  """The details of a signed bank payment that still executes: settling the invoice against a verifikat beside it pays the
  supplier twice, the same refusal as mark-paid (crm#1243). Linked verifikat are not that payment: the bank match is, and
  it stays open."""
  payment = await signed_payment.find_signed_bank_payment(session, company_id, supplier_invoice_id)
  return signed_payment.signed_bank_payment_details(payment) if payment else None


async def _posted_voucher(session: AsyncSession, company_id: Any, journal_entry_id: str) -> Mapping[str, Any] | None:
  try:
    async with session.begin_nested():
      return (
        (
          await session.execute(
            text("""
              SELECT id::text AS id, voucher_series, voucher_number, entry_date, description, status, source_type, fiscal_period_id::text AS fiscal_period_id,
                     company_id::text AS company_id
                FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
            """),
            {"id": journal_entry_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    return None


async def _voucher_lines(session: AsyncSession, journal_entry_id: str) -> Sequence[Mapping[str, Any]]:
  # amount_in_currency is the ONLY column quoted in a foreign invoice's currency: without it every FX line would be
  # unconvertible and the validator would reject vouchers it should accept.
  try:
    async with session.begin_nested():
      return (
        (
          await session.execute(
            text(
              "SELECT account_number, debit_amount, credit_amount, currency, amount_in_currency FROM journal_entry_lines"
              + " WHERE journal_entry_id = CAST(:id AS uuid)"
            ),
            {"id": journal_entry_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    return []


async def validate_voucher_for_supplier_invoice_link(
  session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], journal_entry_id: str, amount: Any = None
) -> ValidateSupplierVoucherResult:
  """Whether a journal entry can be linked as payment for a supplier invoice, with the RPC's guards in the RPC's order,
  so a staged link (MCP) is judged before approval the way the commit will judge it. The RPC stays the authority: the
  posted kontantmetod cut-off (LINK_SI_VOUCHER_CUTOFF_ALREADY_POSTED) is not mirrored here and surfaces at commit.

  `amount` is the stated share of the voucher that is this invoice's, in the invoice's currency; omitted, what the voucher
  has left must fit inside the invoice's remainder."""
  # A stated share is a positive amount to the öre, judged first as in the RPC.
  stated_amount = None if amount is None else round_ore_double(to_double(amount))
  if stated_amount is not None and not (math.isfinite(stated_amount) and stated_amount > 0):
    return _refused("LINK_SI_VOUCHER_AMOUNT_INVALID", {"amount": amount})

  remaining_amount = stored_remaining(invoice)
  if remaining_amount <= AMOUNT_TOLERANCE:
    return _refused("LINK_SI_VOUCHER_INVOICE_FULLY_PAID")

  signed = await _signed_bank_payment(session, company_id, invoice["id"])
  if signed is not None:
    return _refused("SI_BANK_PAYMENT_UNDER_WAY", signed)

  voucher = await _posted_voucher(session, company_id, journal_entry_id)
  if voucher is None:
    return _refused("LINK_SI_VOUCHER_VOUCHER_NOT_FOUND")
  if voucher["status"] != "posted":
    return _refused("LINK_SI_VOUCHER_NOT_POSTED", {"status": voucher["status"]})

  settlement = await resolve_supplier_settlement_side(session, company_id, invoice["id"])
  on_bank_credit = settlement.side == "bank_credit"
  no_side_code: SupplierVoucherLinkErrorCode = "LINK_SI_VOUCHER_NO_BANK_CREDIT" if on_bank_credit else "LINK_SI_VOUCHER_NO_AP_DEBIT"

  if (voucher["source_type"] or "") in EXCLUDED_SOURCE_TYPES:
    return _refused(no_side_code, {"source_type": voucher["source_type"]})

  lines = await _voucher_lines(session, journal_entry_id)
  if not lines:
    return _refused(no_side_code)

  # The label guard below still compares the RAW invoice currency, so a NULL row is rejected exactly as before.
  currency = invoice.get("currency")
  invoice_currency = document_currency(currency)

  # A credit on the owner's private funds settles only on a verifikat that books a purchase (crm#1817). The invoice's line
  # accounts are read only when the verifikat carries such a credit and debits no cost account.
  books_purchase = on_bank_credit and voucher_books_purchase(lines, [])
  credits_owner_funds = any(
    number(line["credit_amount"]) > 0 and line["account_number"] in SUPPLIER_SETTLEMENT_ACCOUNTS_BEYOND_PREFIX[settlement.side] for line in lines
  )
  if on_bank_credit and not books_purchase and credits_owner_funds:
    try:
      async with session.begin_nested():
        books_purchase = voucher_books_purchase(lines, await supplier_invoice_line_posting_accounts(session, invoice["id"]))
    except DBAPIError as e:
      return _refused("LINK_SI_VOUCHER_DB_ERROR", {"reason": pg_error_message(e)})

  side_total = 0.0
  line_currency: str | None = None
  # A settlement-side line with no amount in the invoice's currency fails CLOSED, unless the whole matched side is
  # genuinely SEK-booked: then the fallback below mirrors the RPC's gate, through the predicate the finder shares.
  unconvertible: tuple[str | None] | None = None
  side_lines: list[dict[str, Any]] = []
  for line in lines:
    if not settles_on_account(settlement, line["account_number"], books_purchase):
      continue
    raw_side = number(line["credit_amount"] if settlement.entry_side == "credit" else line["debit_amount"])
    side_lines.append({"currency": line["currency"], "amount_in_currency": line["amount_in_currency"], "sideSek": raw_side})
    side_amount = ledger_line_side_amount_in(line, invoice_currency, settlement.entry_side)
    if side_amount is None:
      if raw_side > 0 and unconvertible is None:
        unconvertible = (line["currency"],)
      continue
    if side_amount <= 0:
      continue
    side_total += float(side_amount)
    if not line_currency:
      line_currency = line["currency"]
  side_total = round_ore_double(side_total)

  if unconvertible is not None:
    mismatch = {"invoice_currency": currency, "line_currency": unconvertible[0]}
    if stated_amount is not None:
      # The fallback reads a kronor voucher as the payment of the invoice's WHOLE remainder and the RPC books the
      # kursdifferens from that; the kronor behind a part of it are not in the books, so a share would book a kursdifferens
      # on a guess.
      return _refused("LINK_SI_VOUCHER_CURRENCY_MISMATCH", {**mismatch, "reason": "amount_needs_invoice_currency"})
    fallback = sek_booked_settlement(side_lines, invoice_currency, invoice.get("exchange_rate"), remaining_amount)
    if not fallback["eligible"]:
      if fallback["reason"] == "fx_deviation_too_large":
        mismatch |= {"reason": "fx_deviation_too_large", "expected_sek": fallback["bookedSek"], "voucher_sek": fallback["sekTotal"]}
      return _refused("LINK_SI_VOUCHER_CURRENCY_MISMATCH", mismatch)
    # Full-remaining settlement, exactly as the RPC computes it (line_currency is None here, no readable line).
    side_total = round_ore_double(remaining_amount)

  if side_total <= 0:
    return _refused(no_side_code)

  # Label guard: a counterparty discriminator, not a unit check (voucher_matching_shared's scorer).
  effective = line_currency if line_currency is not None else currency
  if effective != currency:
    return _refused("LINK_SI_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": currency, "line_currency": effective})

  # Capacity of the settlement side, on both sides as in the RPC: rows for OTHER invoices have used part of it; this
  # invoice's own row is the already-linked guard's.
  side_key = "bank_credit" if on_bank_credit else "ap_debit"
  invoice_id = str(invoice["id"])
  rows = [r for r in await _voucher_payment_rows(session, company_id, [journal_entry_id]) if r["supplier_invoice_id"] != invoice_id]
  if unconvertible is not None and rows:
    return _refused("LINK_SI_VOUCHER_FULLY_ALLOCATED", {"linked_rows": len(rows)})
  if uses_another_currency(rows, invoice_currency):
    return _refused("LINK_SI_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": currency, "reason": "voucher_settles_other_currency"})
  used = used_amount(rows)
  if side_total - used <= AMOUNT_TOLERANCE:
    return _refused("LINK_SI_VOUCHER_FULLY_ALLOCATED", {side_key: side_total, "already_linked": used})
  left = round_ore_double(side_total - used)

  if stated_amount is None:
    if left > remaining_amount + AMOUNT_TOLERANCE:
      return _refused("LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {side_key: left, "remaining": round_ore_double(remaining_amount)})
  elif stated_amount > remaining_amount + AMOUNT_TOLERANCE:
    return _refused("LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"amount": stated_amount, "remaining": round_ore_double(remaining_amount)})
  elif stated_amount > left + AMOUNT_TOLERANCE:
    return _refused("LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER", {"amount": stated_amount, "available": left, side_key: side_total, "already_linked": used})

  if await _already_linked(session, company_id, invoice_id, journal_entry_id):
    return _refused("LINK_SI_VOUCHER_ALREADY_LINKED")

  payment_amount = min(stated_amount if stated_amount is not None else left, left, round_ore_double(remaining_amount))
  remaining_after = max(0, round_ore_double(remaining_amount - payment_amount))
  return ValidateSupplierVoucherResult(
    ok=True,
    ap_debit_amount=left,
    settlement_side=settlement.side,
    ap_line_currency=line_currency,
    voucher=dict(voucher),
    remaining_after=remaining_after,
    is_fully_paid=remaining_after <= AMOUNT_TOLERANCE,
    payment_amount=payment_amount,
    voucher_remaining_after=round_ore_double(left - payment_amount),
  )


async def _already_linked(session: AsyncSession, company_id: Any, invoice_id: str, journal_entry_id: str) -> bool:
  try:
    async with session.begin_nested():
      existing = await session.execute(
        text("""
          SELECT id FROM supplier_invoice_payments
           WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:si AS uuid) AND journal_entry_id = CAST(:je AS uuid) LIMIT 1
        """),
        {"c": str(company_id), "si": invoice_id, "je": journal_entry_id},
      )
      return existing.first() is not None
  except DBAPIError:
    return False


def _registration_refusal(refusal: Mapping[str, Any]) -> LinkOutcome:
  """linkRefusal: a registration refusal as a link refusal; a typed bookkeeping error answers with its own code."""
  error = refusal.get("error")
  error_code = error.get("code") if isinstance(error, Mapping) else getattr(error, "code", None)
  return LinkOutcome(ok=False, code=error_code if isinstance(error_code, str) else refusal["code"], details=refusal.get("details"))


async def _book_registration_before_link(
  session: AsyncSession, user_id: Any, company_id: Any, supplier_invoice_id: str, journal_entry_id: str, amount: Any
) -> LinkOutcome:
  """The registration-first step of a voucher link: when the invoice must be booked first, validates the link (the RPC
  re-checks it) and runs the Bokför step; a no-op otherwise, with no read beyond the company setting. `result` carries
  journalEntryId, the registration booked here or None."""
  ctx = OperationContext(session=session, company_id=company_id, user_id=user_id, log=log)
  plan = await registration_first.plan_registration_before_settlement_by_id(ctx, supplier_invoice_id)
  if not plan["ok"]:
    return _registration_refusal(plan)
  if not plan["required"]:
    return LinkOutcome(ok=True, result={"journalEntryId": None})

  try:
    async with session.begin_nested():
      invoice = (
        (
          await session.execute(
            text("""
              SELECT id::text AS id, currency, total, paid_amount, remaining_amount, due_date::text AS due_date, exchange_rate
                FROM supplier_invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)
            """),
            {"i": supplier_invoice_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    return LinkOutcome(ok=False, code="LINK_SI_VOUCHER_DB_ERROR", details={"reason": pg_error_message(e)})
  if invoice is None:
    return LinkOutcome(ok=False, code="LINK_SI_VOUCHER_INVOICE_NOT_FOUND")

  validation = await validate_voucher_for_supplier_invoice_link(session, company_id, invoice, journal_entry_id, amount)
  if not validation.ok:
    return LinkOutcome(ok=False, code=validation.code, details=validation.details)

  booked = await registration_first.book_registration_before_settlement(ctx, plan)
  if not booked["ok"]:
    return _registration_refusal(booked)
  return LinkOutcome(ok=True, result={"journalEntryId": booked["journalEntryId"] if booked["bookedHere"] else None})


async def link_supplier_invoice_to_voucher(
  session: AsyncSession,
  user_id: Any,
  company_id: Any,
  *,
  supplier_invoice_id: str,
  journal_entry_id: str,
  notes: str | None = None,
  amount: Any = None,
  registration_in_ledger: bool = False,
  link_basis: ScopeFreeLinkBasis | None = None,
) -> LinkOutcome:
  """Atomically link an existing posted verifikat as payment for a supplier invoice (purchasing's
  link_supplier_invoice_to_voucher RPC), then emit supplier_invoice.paid when the link settled it in full, anchor the
  retained document, auto-reconcile the bank row and retire stale suggestions. `result` carries paymentId,
  invoiceStatus, paidAmount, remainingAmount, paymentAmount, journalEntryId, voucherRemaining, reconciledTransactionId and
  registrationJournalEntryId (the registration verifikat this link booked first, else None).

  `amount` is the share of the voucher that is this invoice's, in the invoice's currency. `registration_in_ledger` is set
  only by the provider-migration pass (bulk_reconcile_supplier_vouchers): its invoices' registrations arrived with the
  imported SIE journal, unlinked, so a missing link does not mean unbooked there. Every other caller leaves it unset, and a
  deferring company's unbooked invoice is booked first, so the linked voucher's 244x debit clears a skuld the ledger
  carries. `link_basis` says why the pair is linked, on a door no person chose it on."""
  signed = await _signed_bank_payment(session, company_id, supplier_invoice_id)
  if signed is not None:
    return LinkOutcome(ok=False, code="SI_BANK_PAYMENT_UNDER_WAY", details=signed)

  registration_journal_entry_id: str | None = None
  if not registration_in_ledger:
    registration = await _book_registration_before_link(session, user_id, company_id, supplier_invoice_id, journal_entry_id, amount)
    if not registration.ok:
      return registration
    registration_journal_entry_id = (registration.result or {})["journalEntryId"]

  # A foreign-currency invoice can get a kursdifferens verifikat from the RPC, so its payment event is recorded first and
  # the RPC links it to that draft before the number is drawn. Off: nothing is read or built.
  try:
    business_events = await posting_port.record_events_for_sql(
      session,
      company_id,
      events=lambda: voucher_link_events(
        session,
        company_id,
        side="supplier",
        invoice_id=supplier_invoice_id,
        journal_entry_id=journal_entry_id,
        amount=amount,
        link_basis=link_basis,
      ),
    )
  except PortStub:
    raise
  except Exception as e:
    # strict: an event that could not be recorded stops the link before any number.
    reason = pg_error_message(e) if isinstance(e, DBAPIError) else str(e)
    log.error(
      "link_supplier_invoice_to_voucher business event not recorded (strict)", companyId=str(company_id), supplierInvoiceId=supplier_invoice_id, error=reason
    )
    return LinkOutcome(ok=False, code="LINK_SI_VOUCHER_DB_ERROR", details={"reason": reason})

  link: dict[str, Any] = {"supplier_invoice_id": supplier_invoice_id, "journal_entry_id": journal_entry_id, "notes": notes, "amount": amount}
  if link_basis is not None:
    link["link_basis"] = link_basis
  if business_events is not None:
    link["business_events"] = business_events
  try:
    async with session.begin_nested():
      result = await posting_port.commit_sql_posting(session, company_id, user_id, fn="link_supplier_invoice_to_voucher", args=[link])
  except DBAPIError as e:
    message = pg_error_message(e)
    log.error(
      "link_supplier_invoice_to_voucher RPC error",
      companyId=str(company_id),
      userId=str(user_id),
      supplierInvoiceId=supplier_invoice_id,
      journalEntryId=journal_entry_id,
      message=message,
    )
    return LinkOutcome(ok=False, code="LINK_SI_VOUCHER_DB_ERROR", details={"reason": message})

  if not result:
    return LinkOutcome(ok=False, code="LINK_SI_VOUCHER_DB_ERROR", details={"reason": "empty RPC response"})
  if not result.get("ok"):
    return LinkOutcome(ok=False, code=result.get("code"), details=result.get("details"))

  # The now-updated invoice for the supplier_invoice.paid payload (the full row, as the event type wants it).
  try:
    async with session.begin_nested():
      invoice = (
        (
          await session.execute(
            text("SELECT * FROM supplier_invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"),
            {"i": supplier_invoice_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    invoice = None
  if invoice is not None:
    await emit_supplier_invoice_paid_if_settled(
      session,
      {
        "newStatus": result["invoice_status"],
        "supplierInvoice": dict(invoice),
        "paymentAmount": result["payment_amount"],
        "userId": str(user_id),
        "companyId": str(company_id),
      },
    )

  await anchor_supplier_invoice_document(session, company_id, supplier_invoice_id)

  reconciled_transaction_id: str | None = None
  try:
    recon = await auto_reconcile_transaction_for_linked_voucher(session, company_id, user_id, journal_entry_id, supplier_invoice_id=supplier_invoice_id)
    reconciled_transaction_id = (recon or {}).get("linkedTransactionId")
  except Exception as err:
    log.warning(
      "auto-reconcile of bank transaction after supplier voucher link failed (non-blocking)",
      companyId=str(company_id),
      supplierInvoiceId=supplier_invoice_id,
      journalEntryId=journal_entry_id,
      reason=str(err),
    )

  if result["invoice_status"] == "paid":
    await clear_settled_invoice_suggestions(session, company_id, "supplier_invoice", supplier_invoice_id)

  return LinkOutcome(
    ok=True,
    result={
      "paymentId": result["payment_id"],
      "invoiceStatus": result["invoice_status"],
      "paidAmount": result["paid_amount"],
      "remainingAmount": result["remaining_amount"],
      "paymentAmount": result["payment_amount"],
      "journalEntryId": result.get("journal_entry_id"),
      "voucherRemaining": result.get("voucher_remaining"),
      "reconciledTransactionId": reconciled_transaction_id,
      "registrationJournalEntryId": registration_journal_entry_id,
    },
  )
