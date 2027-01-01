"""Turn an invoice-inbox item into a registered supplier invoice, the "Skapa leverantörsfaktura" of the Underlag inbox
(port of src/lib/operations/inbox-convert.ts, ported early by agent.api.08). One implementation behind the invoice-inbox
extension route (POST /items/{id}/convert), the v1 operation inbox-items.convert-to-supplier-invoice
(api.operations.inbox_items) and the approval of a staged conversion (gnubok_create_supplier_invoice_from_inbox,
staged_conversion below), so all three apply the same rules, keep the same notes and emit the same events:

  - the item and the supplier must belong to the company; an item already converted is refused, and so is one a live
    verifikat books already, when the conversion would post a verifikat of its own: the second booking of the purchase
    (api.documents.inbox_item_claim). An item whose invoice was credited, or whose verifikat books nothing any more, is
    released: it is registered again, the new invoice takes its pointer, and a document the old verifikat keeps goes onto
    the new registration as a byte-identical copy (api.supplier_invoices.released_underlag). A conversion that posts
    nothing passes: a company fills its reskontra that way and settles the invoice against the verifikat;
  - a credit note, or a total below zero, is refused (issue #2980): it credits the invoice it references, it is never a
    payable of its own, and the refusal says which invoice that is;
  - särskild löneskatt only on 741x pension lines and never with periodisering; periodisering never with reverse charge
    and only under faktureringsmetoden;
  - reverse charge follows create_supplier_invoice's rules, imported from api.supplier_invoices.create: a foreign supplier
    defaults to it, vat_treatment follows the flag, every line carries rate 0 and the payable is the net (omvänd
    skattskyldighet, ML 16 kap 6-16 §§);
  - a non-SEK invoice gets Riksbanken's rate for the invoice date unless a rate is given, and is refused when none can be
    had (never a NULL rate);
  - a company that is not VAT-registered books each line's VAT as part of its cost: 0 % on the line, nothing on 2641, the
    full total on 2440;
  - the item's document becomes the supplier invoice's underlag, and the registration verifikat's when one is booked
    (BFL 5 kap 6 §);
  - the invoice's default_dimensions (else the supplier's) and each line's dimensions are stored on the invoice and its
    items, so the registration verifikat, its periodisering and the later payment carry the tags;
  - a company that books on issue gets the registration verifikat through the engine at once; if that fails the invoice is
    removed again, so the item is never marked converted against an unbooked invoice;
  - a duplicate supplier invoice number answers the existing invoice.

A dry run resolves the item, the supplier, the rules and the rate, and computes the invoice (with_verifikat: and the
registration verifikat the commit would post); it allocates no ankomstnummer and writes no invoice, verifikat or supplier
payment details. A refusal writes none of them either.

Each supabase call of the TS was its own: here each statement runs in a savepoint (api.accounts.ops.attempt), so a refused
write answers its error the way PostgREST did and the transaction carries on. Owner functions are called through their
modules so a test can stand in for them, as the TS tests mocked them.
"""

import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message, sqlstate
from api.agent import service as agent
from api.bookkeeping import (
  accruals_accounts,
  accruals_from_invoices,
  accrued_cost_guard,
  booking_mode,
  chart_vat_treatments,
  document_service,
  slp_lines,
  vat_registration,
)
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping import supplier_invoice_line_totals as line_totals
from api.bookkeeping.gross_split import net_vat
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import is_bookkeeping_error, link_basis_columns
from api.bookkeeping.supplier_invoice_registration_lines import rate_for_stored_row_vat
from api.common.api_schemas.purchasing import CreateSupplierInvoiceItemSchema, CreateSupplierInvoiceSchema
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.js_json import js_number, js_to_number
from api.common.structured_errors import get_error_entry
from api.common.zod import js_trim
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.currency import supplier_invoice_rate
from api.dimensions import service as dimensions
from api.documents import inbox_item_claim
from api.documents.channel_context_notes import render_channel_context_notes
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD
from api.documents.inbox_kind import resolve_inbox_kind
from api.documents.operation_context import OperationContext
from api.events import bus
from api.events.types import CoreEvent, SupplierInvoiceConfirmed, SupplierInvoiceRegistered, event
from api.money import Number, from_double, round_ore, to_double
from api.operations.types import OperationOutcome
from api.supplier_invoices import create, released_underlag
from api.supplier_invoices import service as supplier_invoices
from api.supplier_invoices.due_date import resolve_supplier_invoice_due_date
from api.supplier_invoices.duplicate_lookup import read_duplicate_number_holder
from api.supplier_invoices.payment_details_backfill import inbox_stated_payment_details
from api.supplier_invoices.rows import insert_rows, update_rows
from api.suppliers.default_dimensions import invoice_default_dimensions
from api.transactions.payments import payee_registration
from api.vat import service as vat
from api.vat.document_vat import DocumentVatResult, allocate_document_vat
from api.vat.supplier_invoice_line_checks import normalize_vat_rate_to_decimal

type Emit = Callable[[CoreEvent], Awaitable[None]]

_log = structlog.get_logger(__name__)
_REVERSE_CHARGE_KINDS = ("eu_goods", "eu_services")


def _refuse(code: str, details: Any = None, error: BaseException | None = None, message_sv: str | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details, error=error, message_sv=message_sv)


def _failed(error: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def _refused_by_create(result: create.CreateSupplierInvoiceResult) -> OperationOutcome:
  return _refuse(result.code or "SI_CREATE_FAILED", result.details, result.error)


# ── A staged conversion ──────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class StagedConversion:
  """A staged conversion as the service takes it, or why it cannot be: `error` is said in the door's own words when there is
  no registered code, or the code's text says too little."""

  ok: bool
  inbox_item_id: str | None = None
  body: CreateSupplierInvoiceSchema | None = None
  approved_total: Number | None = None
  code: str | None = None
  error: str | None = None


def _finite(raw: Any) -> Number | None:
  if isinstance(raw, bool) or not isinstance(raw, int | float | Decimal):
    return None
  return raw if math.isfinite(raw) else None


def _or(value: Number | None, fallback: Number) -> Number:
  return value if value is not None else fallback


def _js_number_of(value: Any) -> float:
  """`Number(value)` of a staged rate."""
  if isinstance(value, str):
    return js_to_number(value)
  return to_double(value) if isinstance(value, int | float | Decimal) and not isinstance(value, bool) else math.nan


def staged_conversion(params: Mapping[str, Any]) -> StagedConversion:
  """What gnubok_create_supplier_invoice_from_inbox staged, as the input of the one conversion. Staging read the document
  and priced the lines, and those lines are what the approver saw, so they go in as they are: each with its own VAT, and
  with its quantity and price when they make up its amount. A stale or tampered op is refused here, before an
  ankomstnummer is drawn. Where the staged treatment carries no seller VAT its lines carry none either, whatever an op
  staged before the rule still says."""
  inbox_item_id, supplier_id = params.get("inbox_item_id"), params.get("supplier_id")
  number = params.get("supplier_invoice_number")
  invoice_date, due_date = params.get("invoice_date"), params.get("due_date")
  raw_items: Sequence[Mapping[str, Any]] = params.get("items") or []
  if not inbox_item_id or not supplier_id or not isinstance(number, str) or not js_trim(number) or not invoice_date or not due_date or not raw_items:
    return StagedConversion(
      ok=False,
      code="SI_CREATE_INVALID_INPUT",
      error="inbox_item_id, supplier_id, supplier_invoice_number, invoice_date, due_date, and items are required",
    )

  total = _finite(params.get("total"))
  if _finite(params.get("subtotal")) is None or _finite(params.get("vat_amount")) is None or total is None:
    return StagedConversion(ok=False, error="subtotal, vat_amount, and total must be finite numbers")
  staged_rate = params.get("exchange_rate")
  if staged_rate is not None and _finite(staged_rate) is None:
    return StagedConversion(ok=False, error="exchange_rate must be a finite number when provided")
  if any(not isinstance(item.get("account_number"), str) or not re.search(ACCOUNT_NUMBER_RE, item["account_number"]) for item in raw_items):
    return StagedConversion(ok=False, code="SI_CREATE_ITEM_ACCOUNT_MISSING")

  kind = params.get("reverse_charge_kind")
  if kind is not None and kind not in _REVERSE_CHARGE_KINDS:
    return StagedConversion(ok=False, code="SI_CREATE_INVALID_INPUT", error="reverse_charge_kind must be eu_goods or eu_services")

  # The staged treatment is what the approver saw and the caller's word, as an explicit reverse_charge flag is on the other
  # doors, so the flag follows it. An op without one gets the supplier's default.
  raw_treatment = params.get("vat_treatment")
  treatment = raw_treatment if isinstance(raw_treatment, str) and raw_treatment else None
  reverse_charge = treatment == "reverse_charge"
  no_seller_vat = reverse_charge or not vat.treatment_deducts_input_vat(treatment)

  items: list[CreateSupplierInvoiceItemSchema] = []
  for index, item in enumerate(raw_items):
    line_total = _or(_finite(item.get("line_total")), 0)
    quantity = _or(_finite(item.get("quantity")), 1)
    unit_price = _or(_finite(item.get("unit_price")), 0)
    priced = round_ore(to_double(quantity) * to_double(unit_price)) == round_ore(line_total)
    unit = item.get("unit")
    vat_rate = item.get("vat_rate")
    is_number = isinstance(vat_rate, int | float | Decimal) and not isinstance(vat_rate, bool)
    reverse_charge_rate = _js_number_of(item.get("reverse_charge_rate"))
    items.append(
      CreateSupplierInvoiceItemSchema.model_construct(
        description=str(item.get("description") or f"Position {index + 1}"),
        **({"quantity": quantity, "unit": unit if unit is not None else "st", "unit_price": unit_price} if priced else {"amount": line_total}),
        account_number=item["account_number"],
        # Percent-shaped rates (25) are snapped to the statutory set: rows staged before issue #310 carry them, and one
        # books 2500 % VAT downstream.
        vat_rate=0 if no_seller_vat or not is_number else normalize_vat_rate_to_decimal(vat_rate),
        vat_amount=0 if no_seller_vat else _or(_finite(item.get("vat_amount")), 0),
        **({"reverse_charge_rate": reverse_charge_rate} if reverse_charge and reverse_charge_rate in (0.06, 0.12, 0.25) else {}),
        apply_slp=item.get("apply_slp") is True,
        dimensions=item.get("dimensions"),
      )
    )

  given: dict[str, Any] = {}
  if staged_rate is not None:
    given["exchange_rate"] = staged_rate
  if treatment:
    given |= {"vat_treatment": treatment, "reverse_charge": reverse_charge}
  if kind is not None:
    given["reverse_charge_kind"] = kind
  reference = params.get("payment_reference")
  if isinstance(reference, str) and js_trim(reference):
    given["payment_reference"] = js_trim(reference)
  # None is no notes staged: the item's channel context goes in, as on every door.
  if isinstance(params.get("notes"), str):
    given["notes"] = params["notes"]
  return StagedConversion(
    ok=True,
    inbox_item_id=str(inbox_item_id),
    approved_total=total,
    body=CreateSupplierInvoiceSchema.model_construct(
      supplier_id=supplier_id,
      supplier_invoice_number=number,
      invoice_date=invoice_date,
      due_date=due_date,
      currency=params.get("currency") or "SEK",
      # Resolved at staging; a bag that does not parse any more is none. Not omitted: an omitted bag takes the supplier's
      # default, and the approver saw none.
      default_dimensions=dimensions.coerce_dimensions_bag(params.get("default_dimensions")) or {},
      items=items,
      **given,
    ),
  )


# ── The arithmetic ───────────────────────────────────────────────────────────────────────────────────────────


def price_line(
  amount: Number | None, quantity: Number | None, unit_price: Number | None, vat_rate: Number, vat_amount: Number | None = None
) -> tuple[Decimal, Decimal]:
  """A line's line_total and its own VAT: an amount is the line total, else quantity (1) times unit price (0), on the TS's
  doubles; the VAT is the one given (items[].vat_amount), else the net times the rate. Pinned, with document_vat_of_lines
  and invoice_totals, by tests/parity/documents/priced_invoice.expected.json.gz."""
  if amount is not None:
    line_total = round_ore(amount)
  else:
    line_total = round_ore(to_double(_or(quantity, 1)) * to_double(_or(unit_price, 0)))
  return line_total, round_ore(vat_amount if vat_amount is not None else net_vat(to_double(line_total), to_double(vat_rate)))


def document_vat_of_lines(
  priced_items: list[dict[str, Any]], own_vat: Sequence[Number | None], breakdown: Sequence[Mapping[str, Any]] | None
) -> DocumentVatResult:
  """VAT per rate as the document has it, the same rule as create_supplier_invoice: the VAT on the summed base or the stated
  vat_breakdown, spread onto the lines so they sum to it (crm#1367). Writes each line's share onto `priced_items`."""
  document_vat = allocate_document_vat(
    [{"lineTotal": line["line_total"], "rate": line["vat_rate"], "overrideVat": own} for line, own in zip(priced_items, own_vat, strict=True)],
    [{"rate": entry["vat_rate"], "vatAmount": entry["vat_amount"]} for entry in breakdown] if breakdown is not None else None,
  )
  if document_vat.ok:
    for line, line_vat in zip(priced_items, document_vat.line_vat, strict=True):
      line["vat_amount"] = round_ore(line_vat)
      if rate_for_stored_row_vat(to_double(line["line_total"]), to_double(line["vat_rate"]), line_vat) == 0:
        line["vat_rate"] = 0
  return document_vat


_FOLDED_FIELDS = ("line_total", "unit_price", "vat_rate", "vat_amount")


def fold_seller_vat(priced_items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Decimal]:
  """foldSellerVatIntoCost computes on the TS's doubles: the priced lines go in as those numbers, and the lines it rewrote
  come back as Decimals (an untouched line is returned as it was). The second value is the VAT moved."""
  as_doubles = [{**i, **{k: to_double(i[k]) for k in _FOLDED_FIELDS}} for i in priced_items]
  fold = vat_registration.fold_seller_vat_into_cost(as_doubles)
  lines = [
    original if out is doubles else {**out, **{k: from_double(float(out[k])) for k in _FOLDED_FIELDS}}
    for original, doubles, out in zip(priced_items, as_doubles, fold["lines"], strict=True)
  ]
  return lines, from_double(fold["sellerVat"])


def invoice_totals(items: Sequence[Mapping[str, Any]], reverse_charge: bool = False) -> tuple[float, float, Decimal]:
  """The invoice's unrounded subtotal and VAT over its lines, and the payable. `total` and `total_sek` must round identically
  or a SEK invoice ends up one öre apart. Reverse charge: the payable is the net."""
  subtotal = total_vat = 0.0
  for item in items:
    subtotal += to_double(item["line_total"])
    total_vat += to_double(item["vat_amount"])
  return subtotal, total_vat, create.supplier_invoice_payable_total(subtotal, total_vat, reverse_charge)


# ── The conversion ───────────────────────────────────────────────────────────────────────────────────────────


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, BaseException | None]:
  """`.single()`: the row, or the error; no row is (None, None)."""
  result = await attempt(session, sql, params)
  return result.first, result.error


async def convert_inbox_item_to_supplier_invoice(
  ctx: OperationContext,
  inbox_item_id: str,
  body: CreateSupplierInvoiceSchema,
  *,
  dry_run: bool = False,
  emit: Emit | None = None,
  approved_total: Number | None = None,
  with_verifikat: bool = False,
) -> OperationOutcome:
  """`approved_total`: the total the approver of a staged conversion was shown. The header is the lines' on every door; this
  only stops an approval whose lines do not add up to what was approved. `with_verifikat`, with dry_run: the dry run also
  answers the registration verifikat the commit would post (preview.verifikat, None when it posts none now), or the
  commit's refusal of it, such as no open fiscal year."""
  session, company_id, user_id, log = ctx.session, ctx.company_id, ctx.user_id, ctx.log

  async def emit_event(e: CoreEvent) -> None:
    if emit is not None:
      await emit(e)
    else:
      await bus.event_bus.emit(e, session=session)

  # A självfaktura is our own document (crm#1367): it is registered through POST /supplier-invoices, never converted from a
  # supplier's underlag.
  if body.is_self_billed:
    return _refuse("SI_SELF_BILL_UNSUPPORTED", {"reason": "inbox_item_id"})

  stored, fetch_error = await _one(
    session,
    f"SELECT *, {INBOX_ITEM_DOCUMENT_HOLD} FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": inbox_item_id, "c": company_id},
  )
  if fetch_error is not None or stored is None:
    return _refuse("INBOX_ITEM_NOT_FOUND")
  # A credited (or reversed) invoice no longer holds the item, nor does the verifikat its document sits on once that books
  # nothing: the underlag can be registered again. Fails closed on a read error.
  try:
    async with session.begin_nested():
      item, release = await released_underlag.released_for_registration(session, company_id, stored)
  except Exception as err:
    return _failed(err)
  if item.get("created_supplier_invoice_id"):
    return _refuse("INBOX_ITEM_ALREADY_CONVERTED", {"supplier_invoice_id": str(item["created_supplier_invoice_id"])})

  async def credit_note_refusal() -> OperationOutcome:
    target = await supplier_invoices.resolve_inbox_credit_target(session, company_id, item, supplier_id=str(body.supplier_id))
    return _refuse("INBOX_ITEM_IS_CREDIT_NOTE", {"credit_target": target})

  if resolve_inbox_kind(item) == "credit_note":
    return await credit_note_refusal()
  # The other half of this purchase is booked already: registering it would book the purchase twice.
  pair_booked = await agent.refuse_when_pair_booked(session, company_id, inbox_item_id)
  if pair_booked is not None:
    return _refuse(pair_booked["code"], pair_booked["details"], message_sv=pair_booked["message_sv"])

  supplier, supplier_error = await _one(
    session, "SELECT * FROM suppliers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": str(body.supplier_id), "c": company_id}
  )
  if supplier_error is not None or supplier is None:
    return _refuse("SUPPLIER_NOT_FOUND")
  supplier_type = supplier.get("supplier_type") or ""
  # No förfallodatum given: the invoice date plus the supplier's terms.
  invoice_date = str(body.invoice_date)
  due_date = resolve_supplier_invoice_due_date(body.due_date, invoice_date, supplier.get("default_payment_terms"))

  # The stored treatment decides what a line that omits vat_rate falls back to (#2553). A foreign supplier defaults to
  # reverse charge and the treatment follows the flag: the same resolution as POST /supplier-invoices.
  reverse_charge, vat_treatment = create.resolve_supplier_invoice_reverse_charge(
    supplier_type, {"reverse_charge": body.reverse_charge, "vat_treatment": body.vat_treatment}
  )
  reverse_charge_kind = body.reverse_charge_kind
  kind_refusal = create.reverse_charge_kind_refusal(supplier_type, reverse_charge, reverse_charge_kind)
  if kind_refusal is not None:
    return _refused_by_create(kind_refusal)

  # Särskild löneskatt (SLP): the 7533/2514 pair is only lawful on 741x pension premiums and cannot be combined with
  # periodisering on the row.
  if any(line.apply_slp and not slp_lines.is_slp_pension_account(line.account_number) for line in body.items):
    return _refuse("SI_CREATE_SLP_INVALID_ACCOUNT")
  if any(line.apply_slp and (line.accrual_period_start or line.accrual_period_end or line.accrual_balance_account) for line in body.items):
    return _refuse("SI_CREATE_SLP_ACCRUAL")

  # Periodisering requires faktureringsmetoden, and never rides a reverse charge invoice: the expense line carries the VAT
  # base for rutor 20-32, so moving the net to a 17xx/29xx account would corrupt the momsdeklaration.
  has_accrual_items = any(line.accrual_period_start and line.accrual_period_end for line in body.items)
  if has_accrual_items and reverse_charge:
    return _refuse("SI_CREATE_ACCRUAL_REVERSE_CHARGE")
  # The accounting method (periodisering, booking on issue) and the VAT registration the lines depend on, read once. Fail
  # closed (accounted#58): an unreadable row used to mean "accrual, VAT-registered".
  settings, settings_error = await _one(
    session, "SELECT accounting_method, defer_invoice_booking, vat_registered FROM company_settings WHERE company_id = :c", {"c": company_id}
  )
  method = check_accounting_method(SettingsRead(settings, settings_error))
  if not method.ok or settings is None:
    return _refuse(method.code or "SETTINGS_ACCOUNTING_METHOD_MISSING", method.details)
  if has_accrual_items and method.accounting_method != "accrual":
    return _refuse("SI_CREATE_INVALID_INPUT", {"reason": "accrual_requires_accrual_method"})

  # Same currency policy as POST /supplier-invoices and the v1 create: inbox items are AI-extracted, the currency comes off
  # the PDF and the rate never does, so a missing rate is fetched and an unresolvable one refused. Resolved before the
  # arrival number so a refusal burns no ankomstnummer.
  fx = await supplier_invoice_rate.resolve_supplier_invoice_exchange_rate(
    session, currency=body.currency, invoice_date=invoice_date, supplied_rate=body.exchange_rate
  )
  if not fx.ok or fx.rate is None:
    return _refuse("SI_FX_RATE_MISSING", {"currency": fx.currency, "invoice_date": fx.invoiceDate, **({"temporary": True} if fx.temporary else {})})
  rate = fx.rate

  # Kostnadsställe/projekt: the invoice-level bag lands on every generated line, a line's own bag merges over it on the
  # expense line that item books to. The bag sent ({} included), else the supplier's default (accounted#144).
  default_dimensions = invoice_default_dimensions(body.default_dimensions, supplier)

  priced_items: list[dict[str, Any]] = []
  for index, line in enumerate(body.items):
    vat_rate = line.vat_rate if line.vat_rate is not None else vat.default_vat_rate_for_treatment(vat_treatment)
    line_total, vat_amount = price_line(line.amount, line.quantity, line.unit_price, vat_rate, line.vat_amount)
    accrues = bool(line.accrual_period_start and line.accrual_period_end)
    has_amount = line.amount is not None
    priced_items.append(
      {
        "sort_order": index,
        "description": line.description,
        "quantity": 1 if has_amount else _or(line.quantity, 1),
        "unit": "st" if has_amount else (line.unit or "st"),
        "unit_price": line_total if has_amount else _or(line.unit_price, 0),
        "line_total": line_total,
        "account_number": line.account_number,
        "vat_code": line.vat_code or None,
        "vat_rate": vat_rate,
        "vat_amount": vat_amount,
        # Self-assessed RC rate or null: the engine defaults to 25 % huvudregeln.
        "reverse_charge_rate": line.reverse_charge_rate if reverse_charge else None,
        # Periodisering frozen onto the line; an omitted balance account takes the form's suggestion.
        "accrual_period_start": line.accrual_period_start if accrues else None,
        "accrual_period_end": line.accrual_period_end if accrues else None,
        "accrual_balance_account": (
          line.accrual_balance_account
          if line.accrual_balance_account is not None
          else accruals_accounts.suggest_expense_balance_account(line.account_number, str(line.accrual_period_end), invoice_date)
        )
        if accrues
        else None,
        "dimensions": dimensions.coerce_dimensions_bag(line.dimensions) or {},
        "apply_slp": line.apply_slp is True,
      }
    )
  # Reverse charge: the seller charged no Swedish moms, so no line may carry a rate.
  rate_refusal = create.reverse_charge_line_rate_refusal(reverse_charge, priced_items)
  if rate_refusal is not None:
    return _refused_by_create(rate_refusal)
  # Nor may a line sit on an account that declares the purchase in a box of its own: the basis pair would declare it twice.
  account_refusal = create.reverse_charge_account_refusal(
    reverse_charge, priced_items, await chart_vat_treatments.fetch_chart_vat_treatments(session, company_id) if reverse_charge else None
  )
  if account_refusal is not None:
    return _refused_by_create(account_refusal)

  # Before the seller-VAT fold, so a company without avdragsrätt folds the document's VAT into the cost.
  breakdown = None if body.vat_breakdown is None else [{"vat_rate": entry.vat_rate, "vat_amount": entry.vat_amount} for entry in body.vat_breakdown]
  document_vat = document_vat_of_lines(priced_items, [line.vat_amount for line in body.items], breakdown)
  if not document_vat.ok:
    return _refuse(document_vat.code or "VAT_BREAKDOWN_MISMATCH", document_vat.details)

  # Icke momsregistrerad: a company with no avdragsrätt owes the seller the VAT as part of the cost. The editor folds it
  # before it submits; any other caller is folded here, so a line never books 2641 the company can never reclaim.
  folded = fold_seller_vat(priced_items) if vat_registration.seller_vat_is_cost(settings.get("vat_registered"), reverse_charge) else None
  items = folded[0] if folded is not None else priced_items

  # An upplupen kostnad (29xx line) books its months right after the registration: refuse a month that cannot take its entry
  # before an ankomstnummer is drawn (the registration builder checks again).
  if has_accrual_items and booking_mode.books_invoices_on_issue(settings):
    try:
      await accrued_cost_guard.assert_accrued_cost_lines_bookable(session, company_id, invoice_date, items)
    except Exception as err:
      if is_bookkeeping_error(err):
        return _refuse("SI_CREATE_FAILED", error=err)
      raise

  subtotal, total_vat, total = invoice_totals(items, reverse_charge)
  sek = supplier_invoice_rate.supplier_invoice_sek_amounts(rate, subtotal=subtotal, vat_amount=total_vat, total=total)

  # WhatsApp-sourced items: when the request carries NO notes field at all, default to the rendered chat context
  # (representation deltagare + syfte). Presence decides, not truthiness: `notes: ""` is an explicit clear.
  notes = render_channel_context_notes(item.get("channel_context")) if body.notes is None else (js_trim(body.notes) or None)

  # Below zero it credits something, however the document was read: a credit note is never a payable of its own (#2980).
  if total < 0 or subtotal < 0 or to_double(_or(approved_total, 0)) < 0:
    return await credit_note_refusal()

  # Whether confirming posts the registration verifikat: the dry run says what the commit below does.
  books_on_registration = booking_mode.supplier_invoice_books_on_registration(
    settings, {"reverse_charge": reverse_charge, "reverse_charge_kind": reverse_charge_kind}, supplier_type
  )

  # The item is booked already, by its stamp or by the verifikat its document sits on: a verifikat of its own here books the
  # purchase a second time.
  if books_on_registration:
    booking = await inbox_item_claim.booking_state_of_item(session, company_id, item)
    if booking["state"] == "error":
      return _failed(RuntimeError(str(booking["error"].get("message"))))
    if booking["state"] == "booked":
      return _refuse("INBOX_ITEM_ALREADY_BOOKED", {"inbox_item_id": inbox_item_id, "journal_entry_id": booking["journal_entry_id"]})

  # An approval: the registration credits 2440 with the lines plus their VAT, so a total the approver saw that they do not
  # reach stops here, before an ankomstnummer is drawn. Where nothing is deductible, or the company has no avdragsrätt, the
  # lines are the payable by rule and nothing can disagree.
  payable_is_the_lines = reverse_charge or folded is not None or not vat.treatment_deducts_input_vat(vat_treatment)
  if approved_total is not None and not payable_is_the_lines:
    gap = line_totals.supplier_invoice_totals_gap(approved_total, items)
    if line_totals.exceeds_supplier_invoice_totals_tolerance(gap, len(items)):
      log.warn("refused a staged inbox supplier invoice whose lines do not add up to its total", {"inboxItemId": inbox_item_id, "gap": str(gap)})
      entry = get_error_entry("SI_CREATE_TOTALS_MISMATCH")
      incl_vat = js_number(to_double(line_totals.supplier_invoice_lines_incl_vat(items)))
      return _refuse(
        "SI_CREATE_TOTALS_MISMATCH",
        {"gap": gap},
        message_sv=(f"{entry.message_sv if entry else ''} Raderna inklusive moms: {incl_vat}, totalbelopp: {js_number(to_double(round_ore(approved_total)))}."),
      )

  # The invoice as the commit below inserts it, less what only the commit draws (the ankomstnummer) or reads (the payee the
  # document states): the dry run builds its verifikat over this same row.
  document_id = str(item["document_id"]) if item.get("document_id") else None
  invoice_row: dict[str, Any] = {
    "supplier_id": str(body.supplier_id),
    "supplier_invoice_number": body.supplier_invoice_number,
    "invoice_date": invoice_date,
    "due_date": due_date,
    "delivery_date": str(body.delivery_date) if body.delivery_date else None,
    "status": "registered",
    "currency": rate["currency"],
    "exchange_rate": rate["exchangeRate"],
    # Which day's kurs the SEK amounts were translated at (BFL 5 kap).
    "exchange_rate_date": rate["exchangeRateDate"],
    "vat_treatment": vat_treatment,
    "reverse_charge": reverse_charge,
    "reverse_charge_kind": reverse_charge_kind,
    "payment_reference": body.payment_reference or None,
    "subtotal": round_ore(subtotal),
    "subtotal_sek": sek["subtotal_sek"],
    "vat_amount": round_ore(total_vat),
    "vat_amount_sek": sek["vat_amount_sek"],
    "total": total,
    "total_sek": sek["total_sek"],
    "remaining_amount": total,
    "document_id": document_id,
    "notes": notes,
    # Invoice-level bag; the registration, periodisering and payment generators apply it to every line they book.
    "default_dimensions": default_dimensions,
  }

  if dry_run:
    # The registration verifikat as the commit posts it: the same builder over the same row and lines, its accounts judged as
    # the engine judges them. The ankomstnummer, drawn at the commit, only names its text.
    registration: dict[str, Any] | None = None
    if with_verifikat:
      planned = await create.preview_registration_verifikat(
        session,
        company_id,
        _log,
        header={**invoice_row, "id": "", "arrival_number": None, "is_self_billed": False},
        items=items,
        supplier_type=supplier_type,
        supplier_name=supplier.get("name"),
        entity_type=None,
        body={"invoice_date": invoice_date},
        books_on_registration=books_on_registration,
        paid_privately=False,
        total=total,
        vat_amount=total_vat,
        document_id=document_id,
        inbox_item_id=inbox_item_id,
      )
      if isinstance(planned, create.CreateSupplierInvoiceResult):
        return _refused_by_create(planned)
      registration = planned
    previewed = (
      "supplier_invoice_number",
      "invoice_date",
      "due_date",
      "currency",
      "exchange_rate",
      "exchange_rate_date",
      "vat_treatment",
      "reverse_charge",
      "reverse_charge_kind",
      "subtotal",
      "vat_amount",
      "total",
      "total_sek",
      "document_id",
      "notes",
      "default_dimensions",
    )
    preview: dict[str, Any] = {
      "inbox_item_id": inbox_item_id,
      "supplier_id": invoice_row["supplier_id"],
      "supplier_name": supplier.get("name"),
      **{key: invoice_row[key] for key in previewed},
      "items": items,
      "vat_by_rate": document_vat.by_rate,
    }
    if folded is not None:
      preview["vat_registration"] = {
        "vat_registered": False,
        "seller_vat_added_to_cost": folded[1],
        "note": vat_registration.seller_vat_as_cost_note(to_double(folded[1]), to_double(total)),
      }
    preview["would_create_registration_journal_entry"] = books_on_registration
    if registration is not None:
      preview["verifikat"] = registration["verifikat"]
    # Registered again after a credit: the invoice that held the item, and whether the new registration gets its own copy of
    # the document.
    if release["supplier_invoice_id"] or release["copy_from_document_id"]:
      preview["registers_again"] = {
        "released_supplier_invoice_id": release["supplier_invoice_id"],
        "copies_document": release["copy_from_document_id"] is not None,
      }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  # The model's original reading of the underlag, taken before anything is written.
  extraction_snapshot = await agent.snapshot_inbox_extraction(session, company_id, item)

  # The scan (or Peppol's PaymentMeans) read the supplier's giro or IBAN with everything else. The invoice keeps what it
  # states (payee_*), compared with the supplier card before the card is touched (the backfill below).
  supplier_id = str(supplier["id"])
  scanned_supplier = inbox_stated_payment_details(item.get("extracted_data"))
  payee = await payee_registration.assess_registered_payee(session, company_id, supplier_id, scanned_supplier)
  if payee["alert"] is not None:
    log.info("inbox invoice states bank details the supplier card lacks", {"supplierId": supplier_id, "alert": payee["alert"]})

  try:
    arrival_number = await supplier_invoices.get_next_arrival_number(session, company_id)
  except Exception as arrival_error:
    log.error("inbox convert: arrival number allocation failed", {"error": str(arrival_error)})  # noqa: TRY400 - the TS log.error, no traceback
    return _refuse("SI_CREATE_FAILED", {"step": "arrival_number"})

  inserted = await insert_rows(
    session,
    "supplier_invoices",
    # What the document itself says to pay to, validated: a payment compares it with the supplier card instead of trusting
    # either.
    {"user_id": user_id, "company_id": company_id, "arrival_number": arrival_number, **invoice_row, **payee["stated"]},
  )
  if inserted.error is not None or inserted.first is None:
    # A unique-index hit on (company_id, supplier_id, supplier_invoice_number) is a recoverable conflict: the invoice is
    # already registered (often by hand, then converted from the same inbox document). Answer the existing row, read under
    # the company filter, and only server-authoritative fields (never the request body echoed back).
    if (
      inserted.error is not None
      and sqlstate(inserted.error) == "23505"
      and "idx_supplier_invoices_company_supplier_number" in (db_message(inserted.error) or "")
    ):
      holder = await read_duplicate_number_holder(session, company_id, str(body.supplier_id), body.supplier_invoice_number)
      return _refuse("SI_CREATE_DUPLICATE_INVOICE_NUMBER", {"existing": holder})
    return _failed(inserted.error or RuntimeError("Failed to create invoice"))
  # The ledger services and the subscribers take the row as PostgREST returned it: ISO dates, not date objects.
  invoice = pg_row(inserted.first)
  invoice_id = str(invoice["id"])

  async def remove_invoice() -> None:
    """Taken out again when the invoice cannot stand: its items go with it (ON DELETE CASCADE), and the item is never marked
    converted against it."""
    removed = await attempt(session, "DELETE FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": invoice_id, "c": company_id})
    if removed.error is not None:
      log.error("inbox convert: invoice left behind after a failed registration", {"supplierInvoiceId": invoice_id, "error": db_message(removed.error)})

  item_inserts = [{"supplier_invoice_id": invoice_id, **line} for line in items]
  inserted_items = await insert_rows(session, "supplier_invoice_items", item_inserts, returning="id, sort_order")
  if inserted_items.error is not None:
    await remove_invoice()
    return _failed(inserted_items.error)

  registration_journal_entry_id: str | None = None
  # A periodisering month that could not be posted after the registration.
  release_failed = False
  # The released underlag got no copy: the invoice keeps the original, and the person is told (the verifikat is posted and
  # stands).
  copy_failed = False

  async def copy_document(source_document_id: str, journal_entry_id: str | None) -> None:
    async with session.begin_nested():
      await released_underlag.copy_released_underlag(
        session, company_id, user_id, source_document_id=source_document_id, supplier_invoice_id=invoice_id, journal_entry_id=journal_entry_id
      )

  copy_from = release["copy_from_document_id"]
  # #967: deferred companies register WITHOUT booking; ekonomi books later. Kontantmetoden books at payment, except an EU
  # goods acquisition (ML 7 kap. 26 §, supplier_invoice_booking_moment).
  if books_on_registration:
    try:
      journal_entry = await entries.create_supplier_invoice_registration_entry(
        session,
        company_id,
        user_id,
        invoice,
        items,
        supplier_type,
        supplier.get("name"),
        # The posting port's event, while POSTING_EVENTS is on: registered from this inbox item by the person (or the approved
        # operation).
        lambda: {"link_basis": link_basis_columns("user_created"), "inbox_item_id": inbox_item_id},
      )
      if not journal_entry:
        # None means no fiscal period covers invoice_date (every other failure raises). Roll back so the item is never marked
        # converted against an unbooked invoice (an orphan understating 2440/2641).
        await remove_invoice()
        return _refuse("SI_CREATE_NO_FISCAL_PERIOD", {"invoiceDate": invoice["invoice_date"]})
      entry_id = registration_journal_entry_id = str(journal_entry["id"])
      invoice["registration_journal_entry_id"] = entry_id
      await update_rows(session, "supplier_invoices", {"registration_journal_entry_id": entry_id}, "id = CAST(:id AS uuid)", {"id": invoice_id})

      # The verifikat has its underlag (BFL 5 kap 6 §). It was booked from this document. A failed link fails nothing: the
      # verifikat is posted and immutable, and the invoice stays usable. A document that stays on the verifikat of a
      # credited registration goes on as a copy.
      if document_id:
        try:
          if copy_from:
            await copy_document(copy_from, entry_id)
          else:
            await document_service.link_to_journal_entry(session, company_id, document_id, entry_id, link_basis_columns("user_created"))
        except Exception as link_error:
          # Told to the person only for the copy: a plain link that fails has always been logged and anchored later by the
          # nightly sweep.
          copy_failed = bool(copy_from)
          log.warn(
            "inbox convert: document not linked to the registration verifikat",
            {"documentId": document_id, "journalEntryId": entry_id, "error": str(link_error)},
          )

      if has_accrual_items:
        # Schedules + catch-up dissolutions for deferred lines. Never fatal: the registration entry is committed; failures
        # surface on the periodiseringar page.
        id_by_sort_order = {row["sort_order"]: str(row["id"]) for row in inserted_items.rows}
        items_with_ids = [{**line, "id": id_by_sort_order.get(line["sort_order"])} for line in items]
        schedules = await accruals_from_invoices.create_schedules_for_supplier_invoice(session, company_id, user_id, invoice, items_with_ids, entry_id)
        if schedules.failed > 0:
          log.error("accrual schedule creation failed on inbox convert", {"supplierInvoiceId": invoice_id, "failed": schedules.failed})
        release_failed = schedules.releases_failed > 0
    except Exception as err:
      # The engine raised (period lock, unbalanced entry, ...): roll back the invoice for the same reason, then surface the
      # engine's error.
      await remove_invoice()
      if is_bookkeeping_error(err):
        return _refuse("SI_CREATE_FAILED", error=err)
      return _refuse("SI_CREATE_FAILED", {"reason": str(err), "step": "registration_journal_entry"})
  elif copy_from:
    # Registered again with no verifikat now: the invoice gets its own copy of the underlag, which its booking anchors later.
    try:
      await copy_document(copy_from, None)
    except Exception as copy_error:
      copy_failed = True
      log.warn(
        "inbox convert: no copy of the released underlag for the invoice",
        {"documentId": copy_from, "supplierInvoiceId": invoice_id, "error": str(copy_error)},
      )

  # The item names its invoice. Registered again after a credit, the new invoice takes the pointer over from the credited one.
  stamped = await update_rows(
    session,
    "invoice_inbox_items",
    {"created_supplier_invoice_id": invoice_id},
    "id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": inbox_item_id, "c": str(company_id)},
  )
  if stamped.error is not None:
    log.warn(
      "inbox convert: item not marked converted (the invoice stands)",
      {"inboxItemId": inbox_item_id, "supplierInvoiceId": invoice_id, "error": db_message(stamped.error)},
    )
  # An agent's staged registration of the same item is now moot (crm#1074).
  await agent.reject_superseded_inbox_conversions(session, company_id, inbox_item_id, invoice_id)

  # What the document states goes onto the card now the invoice exists, and only what the card lacks, so the invoice can go
  # into a betalfil without a detour to the supplier card; an account the card does not have waits for a person. Never raises.
  if scanned_supplier is not None and payee["backfill"]:
    await supplier_invoices.backfill_supplier_payment_details(session, company_id, supplier_id, scanned_supplier)  # type: ignore[arg-type]

  payee_warning = payee_registration.payee_alert_warning(payee["alert"]) if payee["alert"] is not None else None
  await agent.record_inbox_decision(
    session,
    extraction_snapshot,
    {
      "supplier_invoice_id": invoice_id,
      "journal_entry_id": registration_journal_entry_id,
      "fields": {
        "supplier_name": supplier.get("name"),
        "supplier_org_number": supplier.get("org_number"),
        "invoice_number": body.supplier_invoice_number,
        "invoice_date": invoice_date,
        "due_date": due_date,
        "payment_reference": body.payment_reference,
        "currency": rate["currency"],
        "total": total,
        "vat_amount": round_ore(total_vat),
        "accounts": agent.result_accounts([line["account_number"] for line in items]),
      },
      "lines": await agent.load_entry_lines(session, company_id, registration_journal_entry_id),
    },
    user_id,
    [
      # The item was not converted yet, and the payee was compared with the supplier card.
      agent.passed("already_booked"),
      agent.warned("payee_alert", payee_warning["code"]) if payee_warning is not None else agent.passed("payee_alert"),
    ],
  )

  # After every write: the detectors behind these count this registration too.
  events = (
    SupplierInvoiceRegistered(supplier_invoice=invoice, company_id=str(company_id), user_id=str(user_id)),
    SupplierInvoiceConfirmed(
      inbox_item={**item, "created_supplier_invoice_id": UUID(invoice_id)}, supplier_invoice=invoice, user_id=str(user_id), company_id=str(company_id)
    ),
  )
  for payload in events:
    try:
      await emit_event(event(payload))
    except Exception:
      pass  # non-blocking

  warnings: list[dict[str, str]] = []
  if payee_warning is not None:
    warnings.append({**payee_warning})  # type: ignore[dict-item]
  if release_failed:
    warnings.append({**accruals_from_invoices.ACCRUAL_RELEASE_FAILED_WARNING})
  if copy_failed:
    warnings.append({**released_underlag.RELEASED_UNDERLAG_COPY_FAILED_WARNING})
  return OperationOutcome(
    ok=True,
    created=True,
    data={
      "invoice": invoice,
      "items": item_inserts,
      "registration_journal_entry_id": registration_journal_entry_id,
      "inbox_item_id": inbox_item_id,
    },
    warnings=warnings or None,
  )
