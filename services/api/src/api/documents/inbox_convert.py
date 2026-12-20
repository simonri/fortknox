"""Turn an invoice-inbox item into a registered supplier invoice, the "Skapa leverantörsfaktura" of the Underlag inbox
(port of src/lib/documents/inbox-convert.ts, ported early by documents.api.01). One implementation behind the
invoice-inbox extension route and the v1 operation inbox-items.convert-to-supplier-invoice, so both apply the same
rules:

  - the item and the supplier must belong to the company; an item already converted is refused;
  - a credit note is refused (issue #2980): it credits the invoice it references, it is never a payable of its own,
    and the refusal says which invoice that is;
  - särskild löneskatt only on 741x pension lines and never with periodisering; periodisering never with reverse
    charge and only under faktureringsmetoden;
  - a non-SEK invoice gets Riksbanken's rate for the invoice date unless a rate is given, and is refused when none can
    be had (never a NULL rate);
  - a company that is not VAT-registered books each line's VAT as part of its cost;
  - the item's document becomes the supplier invoice's underlag, and the registration verifikat's when one is booked
    (BFL 5 kap 6 §);
  - the invoice's default_dimensions and each line's dimensions are stored on the invoice and its items;
  - a company that books on issue gets the registration verifikat through the engine at once; if that fails the
    invoice is removed again, so the item is never marked converted against an unbooked invoice;
  - a duplicate supplier invoice number answers the existing invoice.

A dry run resolves the item, the supplier, the rules and the rate, and computes the invoice; it allocates no
ankomstnummer and writes no invoice, verifikat or supplier payment details.

The pieces other modules own (the rate, the SLP and accrual rules, the VAT fold, the registration verifikat, the
credit target, the payment-details backfill) are called through their owners' services. Each supabase call of the TS
was its own: here each statement runs through `repository.fetch` (a savepoint), so a refused write answers `{error}`
the way PostgREST did and the transaction carries on.
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.rows import pg_row
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.common.logger import Logger
from api.currency import service as currency
from api.dimensions import service as dimensions
from api.documents import repository
from api.documents.channel_context_notes import render_channel_context_notes
from api.documents.inbox_kind import resolve_inbox_kind
from api.events import bus
from api.events.types import CoreEvent, SupplierInvoiceConfirmed, SupplierInvoiceRegistered, event
from api.money import Number, from_double, round_ore, to_double
from api.supplier_invoices import service as supplier_invoices
from api.vat import service as vat

type Emit = Callable[[CoreEvent], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class OperationContext:
  """lib/operations/types.ts OperationContext: `{ supabase, companyId, userId, log }`."""

  session: AsyncSession
  company_id: UUID
  user_id: UUID
  log: Logger


@dataclass(frozen=True, slots=True)
class ConvertOutcome:
  """OperationOutcome<ConvertInboxItemResult>: ok with `data` (`created`) or a dry-run `preview`, or a failure with a
  registry `code` and `details`, or a thrown `error`."""

  ok: bool
  data: dict[str, Any] | None = None
  created: bool = False
  dry_run: bool = False
  preview: dict[str, Any] | None = None
  code: str | None = None
  details: dict[str, Any] | None = None
  error: Any = None


def _refuse(code: str, details: dict[str, Any] | None = None, error: Any = None) -> ConvertOutcome:
  return ConvertOutcome(ok=False, code=code, details=details, error=error)


def _failed(error: Any) -> ConvertOutcome:
  return ConvertOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def _given(body: CreateSupplierInvoiceSchema, name: str) -> bool:
  """Whether the request carried the field at all (`body.x !== undefined`)."""
  return name in body.model_fields_set and getattr(body, name) is not None


def price_line(amount: Number | None, quantity: Number | None, unit_price: Number | None, vat_rate: Number) -> tuple[Decimal, Decimal]:
  """A priced item's line_total and vat_amount, as convertInboxItemToSupplierInvoice computed them inline: an amount
  is the line total, else quantity (1) times unit price (0), each through roundOre on the TS's doubles, and the moms is
  roundOre(line_total * vat_rate). Pinned by tests/parity/documents/priced_invoice.expected.json.gz."""
  if amount is not None:
    line_total = round_ore(amount)
  else:
    line_total = round_ore(to_double(quantity if quantity is not None else 1) * to_double(unit_price if unit_price is not None else 0))
  return line_total, round_ore(to_double(line_total) * to_double(vat_rate))


_FOLDED_FIELDS = ("line_total", "unit_price", "vat_rate", "vat_amount")


def _fold_seller_vat_into_cost(priced_items: list[dict[str, Any]]) -> dict[str, Any]:
  """bookkeeping's foldSellerVatIntoCost computes on the TS's doubles: the priced lines go in as those numbers, and the
  lines it rewrote come back as Decimals (an untouched line is returned as it was)."""
  as_doubles = [{**i, **{k: to_double(i[k]) for k in _FOLDED_FIELDS}} for i in priced_items]
  fold = bookkeeping.fold_seller_vat_into_cost(as_doubles)
  lines = [
    original if out is doubles else {**out, **{k: from_double(float(out[k])) for k in _FOLDED_FIELDS}}
    for original, doubles, out in zip(priced_items, as_doubles, fold["lines"], strict=True)
  ]
  return {"lines": lines, "sellerVat": from_double(fold["sellerVat"])}


def invoice_totals(items: list[dict[str, Any]]) -> tuple[Decimal, Decimal, Decimal]:
  """The invoice's unrounded subtotal and moms over the (folded) items, and its total rounded to the öre. The stored
  subtotal and vat_amount are these through round_ore."""
  subtotal = sum((Decimal(str(i["line_total"])) for i in items), Decimal(0))
  total_vat = sum((Decimal(str(i["vat_amount"])) for i in items), Decimal(0))
  # `total` and `total_sek` must round identically or a SEK invoice ends up one öre apart.
  return subtotal, total_vat, round_ore(subtotal + total_vat)


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
  """`.single()`: the row, or the error (a missing row is an error too)."""
  fetched = await repository.fetch(session, sql, params)
  if fetched.error is not None:
    return None, fetched.error
  if len(fetched.rows) != 1:
    return None, {"code": "PGRST116", "message": "JSON object requested, multiple (or no) rows returned"}
  return fetched.rows[0], None


async def convert_inbox_item_to_supplier_invoice(
  ctx: OperationContext,
  inbox_item_id: str,
  body: CreateSupplierInvoiceSchema,
  *,
  dry_run: bool = False,
  emit: Emit | None = None,
) -> ConvertOutcome:
  session, company_id, user_id, log = ctx.session, ctx.company_id, ctx.user_id, ctx.log

  async def emit_event(e: CoreEvent) -> None:
    if emit is not None:
      await emit(e)
    else:
      await bus.event_bus.emit(e, session=session)

  item, fetch_error = await _one(
    session,
    "SELECT * FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": inbox_item_id, "c": company_id},
  )
  if fetch_error is not None or item is None:
    return _refuse("INBOX_ITEM_NOT_FOUND")
  if item.get("created_supplier_invoice_id"):
    return _refuse("INBOX_ITEM_ALREADY_CONVERTED", {"supplier_invoice_id": str(item["created_supplier_invoice_id"])})
  if resolve_inbox_kind(item) == "credit_note":
    credit_target = await supplier_invoices.resolve_inbox_credit_target(session, company_id, item, supplier_id=str(body.supplier_id))
    return _refuse("INBOX_ITEM_IS_CREDIT_NOTE", {"credit_target": credit_target})

  supplier, supplier_error = await _one(
    session, "SELECT * FROM suppliers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": str(body.supplier_id), "c": company_id}
  )
  if supplier_error is not None or supplier is None:
    return _refuse("SUPPLIER_NOT_FOUND")

  # The scan read the supplier's giro or IBAN with everything else: a supplier that lacks them takes them now, so the
  # invoice can go into a betalfil without a detour to the supplier card. A write: commit only.
  extracted = item.get("extracted_data")
  scanned_supplier = extracted.get("supplier") if isinstance(extracted, dict) else None
  if scanned_supplier and not dry_run:
    await supplier_invoices.backfill_supplier_payment_details(session, company_id, str(supplier["id"]), scanned_supplier)

  # Särskild löneskatt (SLP): the 7533/2514 pair is only lawful on 741x pension premiums and cannot be combined with
  # periodisering on the row.
  if any(line.apply_slp and not bookkeeping.is_slp_pension_account(line.account_number) for line in body.items):
    return _refuse("SI_CREATE_SLP_INVALID_ACCOUNT")
  if any(line.apply_slp and (line.accrual_period_start or line.accrual_period_end or line.accrual_balance_account) for line in body.items):
    return _refuse("SI_CREATE_SLP_ACCRUAL")

  # Periodisering requires faktureringsmetoden, and never rides a reverse charge invoice: the expense line carries the
  # VAT base for rutor 20-32.
  has_accrual_items = any(line.accrual_period_start and line.accrual_period_end for line in body.items)
  if has_accrual_items and body.reverse_charge:
    return _refuse("SI_CREATE_ACCRUAL_REVERSE_CHARGE")
  settings, _ = await _one(
    session, "SELECT accounting_method, defer_invoice_booking, vat_registered FROM company_settings WHERE company_id = :c", {"c": company_id}
  )
  if has_accrual_items and ((settings or {}).get("accounting_method") or "accrual") != "accrual":
    return _refuse("SI_CREATE_INVALID_INPUT", {"reason": "periodisering requires faktureringsmetoden (accrual)"})

  # Same currency policy as POST /supplier-invoices and the v1 create: a missing rate is fetched and an unresolvable
  # one refused, before the arrival number so a refusal burns no ankomstnummer.
  fx = await currency.resolve_supplier_invoice_exchange_rate(session, currency=body.currency, invoice_date=body.invoice_date, supplied_rate=body.exchange_rate)
  if not fx["ok"]:
    return _refuse("SI_FX_RATE_MISSING", {"currency": fx["currency"], "invoice_date": fx["invoiceDate"]})
  rate = fx["rate"]

  # The stored treatment decides what a line that omits vat_rate falls back to (#2553).
  vat_treatment = body.vat_treatment or "standard_25"

  # Kostnadsställe/projekt: the invoice-level bag lands on every generated line, a line's own bag merges over it.
  default_dimensions = dimensions.coerce_dimensions_bag(body.default_dimensions) or {}

  priced_items: list[dict[str, Any]] = []
  for index, line in enumerate(body.items):
    vat_rate = line.vat_rate if line.vat_rate is not None else vat.default_vat_rate_for_treatment(vat_treatment)
    line_total, vat_amount = price_line(line.amount, line.quantity, line.unit_price, vat_rate)
    accrues = bool(line.accrual_period_start and line.accrual_period_end)
    priced_items.append(
      {
        "sort_order": index,
        "description": line.description,
        "quantity": 1 if line.amount is not None else (line.quantity if line.quantity is not None else 1),
        "unit": "st" if line.amount is not None else (line.unit or "st"),
        "unit_price": line_total if line.amount is not None else (line.unit_price if line.unit_price is not None else 0),
        "line_total": line_total,
        "account_number": line.account_number,
        "vat_code": line.vat_code or None,
        "vat_rate": vat_rate,
        "vat_amount": vat_amount,
        # Self-assessed RC rate or null: the engine defaults to 25 % huvudregeln.
        "reverse_charge_rate": (line.reverse_charge_rate if line.reverse_charge_rate is not None else None) if body.reverse_charge else None,
        # Periodisering frozen onto the line; the balance account defaults from the cost account's BAS convention.
        "accrual_period_start": line.accrual_period_start if accrues else None,
        "accrual_period_end": line.accrual_period_end if accrues else None,
        "accrual_balance_account": (line.accrual_balance_account or bookkeeping.suggest_balance_account("expense", line.account_number)) if accrues else None,
        "dimensions": dimensions.coerce_dimensions_bag(line.dimensions) or {},
        "apply_slp": line.apply_slp is True,
      }
    )
  # Icke momsregistrerad: a company with no avdragsrätt owes the seller the VAT as part of the cost, so a line never
  # books 2641 the company can never reclaim.
  seller_vat_fold = (
    _fold_seller_vat_into_cost(priced_items) if bookkeeping.seller_vat_is_cost((settings or {}).get("vat_registered"), body.reverse_charge is True) else None
  )
  items: list[dict[str, Any]] = seller_vat_fold["lines"] if seller_vat_fold else priced_items

  subtotal, total_vat, total = invoice_totals(items)
  sek = currency.supplier_invoice_sek_amounts(rate, subtotal=subtotal, vat_amount=total_vat, total=total)

  # WhatsApp-sourced items: when the request carries NO notes field at all, default to the rendered chat context.
  # Presence decides, not truthiness: `notes: ""` is an explicit clear.
  notes = render_channel_context_notes(item.get("channel_context")) if not _given(body, "notes") else (body.notes.strip() or None)

  if dry_run:
    preview: dict[str, Any] = {
      "inbox_item_id": inbox_item_id,
      "supplier_id": str(body.supplier_id),
      "supplier_name": supplier.get("name"),
      "supplier_invoice_number": body.supplier_invoice_number,
      "invoice_date": body.invoice_date,
      "due_date": body.due_date,
      "currency": rate["currency"],
      "exchange_rate": rate["exchangeRate"],
      "exchange_rate_date": rate["exchangeRateDate"],
      "vat_treatment": vat_treatment,
      "reverse_charge": body.reverse_charge or False,
      "subtotal": round_ore(subtotal),
      "vat_amount": round_ore(total_vat),
      "total": total,
      "total_sek": sek["total_sek"],
      "document_id": item.get("document_id") or None,
      "notes": notes,
      "default_dimensions": default_dimensions,
      "items": items,
    }
    if seller_vat_fold:
      preview["vat_registration"] = {
        "vat_registered": False,
        "seller_vat_added_to_cost": seller_vat_fold["sellerVat"],
        "note": bookkeeping.seller_vat_as_cost_note(to_double(seller_vat_fold["sellerVat"]), to_double(total)),
      }
    preview["would_create_registration_journal_entry"] = bookkeeping.books_invoices_on_issue(settings)
    return ConvertOutcome(ok=True, dry_run=True, preview=preview)

  try:
    arrival_number = await supplier_invoices.get_next_arrival_number(session, company_id)
  except Exception as arrival_error:
    log.error("inbox convert: arrival number allocation failed", {"error": str(arrival_error)})  # noqa: TRY400 - the TS log.error, no traceback
    return _refuse("SI_CREATE_FAILED", {"step": "arrival_number"})

  inserted = await repository.fetch(
    session,
    """
      INSERT INTO supplier_invoices
        (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, delivery_date,
         status, currency, exchange_rate, exchange_rate_date, vat_treatment, reverse_charge, payment_reference, subtotal,
         subtotal_sek, vat_amount, vat_amount_sek, total, total_sek, remaining_amount, document_id, notes, default_dimensions)
      VALUES
        (:u, :c, CAST(CAST(:supplier AS text) AS uuid), :arrival, :number, CAST(CAST(:invoice_date AS text) AS date), CAST(CAST(:due_date AS text) AS date),
         CAST(CAST(:delivery_date AS text) AS date), 'registered', :currency, :rate, CAST(CAST(:rate_date AS text) AS date), :vat_treatment, :reverse_charge,
         :payment_reference, :subtotal, :subtotal_sek, :vat_amount, :vat_amount_sek, :total, :total_sek, :total, :document_id,
         :notes, CAST(:default_dimensions AS jsonb))
      RETURNING *
    """,
    {
      "u": user_id,
      "c": company_id,
      "supplier": str(body.supplier_id),
      "arrival": arrival_number,
      "number": body.supplier_invoice_number,
      "invoice_date": str(body.invoice_date),
      "due_date": str(body.due_date),
      "delivery_date": str(body.delivery_date) if body.delivery_date else None,
      "currency": rate["currency"],
      "rate": rate["exchangeRate"],
      "rate_date": rate["exchangeRateDate"],
      "vat_treatment": vat_treatment,
      "reverse_charge": body.reverse_charge or False,
      "payment_reference": body.payment_reference or None,
      "subtotal": round_ore(subtotal),
      "subtotal_sek": sek["subtotal_sek"],
      "vat_amount": round_ore(total_vat),
      "vat_amount_sek": sek["vat_amount_sek"],
      "total": total,
      "total_sek": sek["total_sek"],
      "document_id": item.get("document_id") or None,
      "notes": notes,
      "default_dimensions": json.dumps(default_dimensions),
    },
  )
  invoice = inserted.first
  if inserted.error is not None or invoice is None:
    # A unique-index hit on (company_id, supplier_id, supplier_invoice_number) is a recoverable conflict: answer the
    # existing row, read under the company filter, with server-authoritative fields only.
    pg_err = inserted.error or {}
    if pg_err.get("code") == "23505" and "idx_supplier_invoices_company_supplier_number" in (pg_err.get("message") or ""):
      existing = (
        await repository.fetch(
          session,
          """
            SELECT id, supplier_invoice_number, status FROM supplier_invoices
            WHERE company_id = :c AND supplier_id = CAST(CAST(:s AS text) AS uuid) AND supplier_invoice_number = :n
          """,
          {"c": company_id, "s": str(body.supplier_id), "n": body.supplier_invoice_number},
        )
      ).first
      credit_note_id: str | None = None
      if existing is not None and existing["status"] == "credited":
        credit_note = (
          await repository.fetch(
            session,
            "SELECT id FROM supplier_invoices WHERE company_id = :c AND credited_invoice_id = :id AND is_credit_note = true",
            {"c": company_id, "id": existing["id"]},
          )
        ).first
        credit_note_id = str(credit_note["id"]) if credit_note is not None else None
      return _refuse(
        "SI_CREATE_DUPLICATE_INVOICE_NUMBER",
        {
          "existing": {
            "id": str(existing["id"]),
            "supplier_invoice_number": existing["supplier_invoice_number"],
            "status": existing["status"],
            "credit_note_id": credit_note_id,
          }
          if existing is not None
          else None
        },
      )
    return _failed(inserted.error or RuntimeError("Failed to create invoice"))

  invoice_id = invoice["id"]
  item_inserts = [{"supplier_invoice_id": str(invoice_id), **line} for line in items]
  inserted_items = await _insert_items(session, item_inserts)
  if inserted_items.error is not None:
    await repository.fetch(session, "DELETE FROM supplier_invoices WHERE id = :id", {"id": invoice_id})
    return _failed(inserted_items.error)

  registration_journal_entry_id: str | None = None
  # #967: deferred companies register WITHOUT booking; ekonomi books later.
  if bookkeeping.books_invoices_on_issue(settings):
    # The ledger services take the row as PostgREST returned it: ISO dates, not date objects.
    ledger_invoice = pg_row(invoice)
    try:
      journal_entry = await bookkeeping.create_supplier_invoice_registration_entry(
        session, company_id, user_id, ledger_invoice, items, supplier.get("supplier_type"), supplier.get("name")
      )
      if journal_entry:
        registration_journal_entry_id = str(journal_entry["id"])
        invoice["registration_journal_entry_id"] = journal_entry["id"]
        await repository.fetch(
          session, "UPDATE supplier_invoices SET registration_journal_entry_id = :je WHERE id = :id", {"je": journal_entry["id"], "id": invoice_id}
        )
        if item.get("document_id"):
          await repository.fetch(
            session,
            "UPDATE document_attachments SET journal_entry_id = :je WHERE id = :d AND company_id = :c",
            {"je": journal_entry["id"], "d": item["document_id"], "c": company_id},
          )
        if has_accrual_items:
          # Schedules + catch-up dissolutions for deferred lines. Never fatal: the registration entry is committed;
          # failures surface on the periodiseringar page.
          id_by_sort_order = {r["sort_order"]: r["id"] for r in inserted_items.rows}
          items_with_ids = [{**line, "id": id_by_sort_order.get(line["sort_order"])} for line in items]
          schedule_result = await bookkeeping.create_schedules_for_supplier_invoice(
            session, company_id, user_id, ledger_invoice, items_with_ids, journal_entry["id"]
          )
          if schedule_result.failed > 0:
            log.error("accrual schedule creation failed on inbox convert", {"supplierInvoiceId": str(invoice_id), "failed": schedule_result.failed})
      else:
        # None means no fiscal period covers invoice_date (every other failure raises). Roll back so the item is never
        # marked converted against an unbooked invoice (an orphan understating 2440/2641).
        await repository.fetch(session, "DELETE FROM supplier_invoices WHERE id = :id AND company_id = :c", {"id": invoice_id, "c": company_id})
        return _refuse("SI_CREATE_NO_FISCAL_PERIOD", {"invoiceDate": _iso(invoice.get("invoice_date"))})
    except Exception as err:
      # The engine raised (period lock, unbalanced entry, ...): roll back the invoice, then surface the engine's error.
      await repository.fetch(session, "DELETE FROM supplier_invoices WHERE id = :id AND company_id = :c", {"id": invoice_id, "c": company_id})
      if bookkeeping.is_bookkeeping_error(err):
        return _refuse("SI_CREATE_FAILED", error=err)
      return _refuse("SI_CREATE_FAILED", {"reason": str(err), "step": "registration_journal_entry"})

  try:
    await emit_event(event(SupplierInvoiceRegistered(supplier_invoice=invoice, company_id=str(company_id), user_id=str(user_id))))
  except Exception:
    pass  # non-blocking

  await repository.fetch(
    session,
    "UPDATE invoice_inbox_items SET created_supplier_invoice_id = :si WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"si": invoice_id, "id": inbox_item_id, "c": company_id},
  )

  try:
    await emit_event(
      event(
        SupplierInvoiceConfirmed(
          inbox_item={**item, "created_supplier_invoice_id": invoice_id}, supplier_invoice=invoice, user_id=str(user_id), company_id=str(company_id)
        )
      )
    )
  except Exception:
    pass  # non-blocking

  return ConvertOutcome(
    ok=True,
    created=True,
    data={
      "invoice": invoice,
      "items": item_inserts,
      "registration_journal_entry_id": registration_journal_entry_id,
      "inbox_item_id": inbox_item_id,
    },
  )


def _iso(value: Any) -> Any:
  return value.isoformat() if hasattr(value, "isoformat") else value


_ITEM_COLUMNS = (
  "supplier_invoice_id",
  "sort_order",
  "description",
  "quantity",
  "unit",
  "unit_price",
  "line_total",
  "account_number",
  "vat_code",
  "vat_rate",
  "vat_amount",
  "reverse_charge_rate",
  "accrual_period_start",
  "accrual_period_end",
  "accrual_balance_account",
  "dimensions",
  "apply_slp",
)


async def _insert_items(session: AsyncSession, rows: list[dict[str, Any]]) -> repository.Fetched:
  """`.insert(rows).select('id, sort_order')`: one statement for every row, all or none."""
  values: list[str] = []
  params: dict[str, Any] = {}
  for n, row in enumerate(rows):
    cells: list[str] = []
    for column in _ITEM_COLUMNS:
      key = f"{column}_{n}"
      value = row.get(column)
      if column == "dimensions":
        params[key] = json.dumps(value if value is not None else {})
        cells.append(f"CAST(:{key} AS jsonb)")
      elif column in ("accrual_period_start", "accrual_period_end"):
        params[key] = str(value) if value is not None else None
        cells.append(f"CAST(CAST(:{key} AS text) AS date)")
      elif column == "supplier_invoice_id":
        params[key] = value
        cells.append(f"CAST(:{key} AS uuid)")
      else:
        params[key] = value
        cells.append(f":{key}")
    values.append(f"({', '.join(cells)})")
  return await repository.fetch(
    session, f"INSERT INTO supplier_invoice_items ({', '.join(_ITEM_COLUMNS)}) VALUES {', '.join(values)} RETURNING id, sort_order", params
  )
