"""Registering a supplier invoice (leverantörsfaktura): port of src/lib/supplier-invoices/create.ts (ported early by
purchasing.api.01 for POST /supplier-invoices).

The one implementation behind every door that creates one from a request body (the dashboard route and the v1 REST
route). Returns a result instead of an HTTP response so the doors keep their own error envelopes while sharing the
codes. Owner functions are called through their modules so a test can stand in for them, as the TS tests mocked them.
"""

import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message, sqlstate
from api.bookkeeping import accruals_accounts, accruals_from_invoices, booking_mode, document_service, engine, slp_lines, vat_registration
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import is_bookkeeping_error, link_basis_columns
from api.bookkeeping.supplier_invoice_description import build_supplier_description
from api.common.error_messages import get_error_message
from api.companies.entity_type import parse_entity_type
from api.currency import supplier_invoice_rate
from api.events.bus import event_bus
from api.events.types import SupplierInvoicePaid, SupplierInvoiceRegistered, event
from api.expenses import claims_service
from api.expenses.payer import owner_fallback_name, resolve_expense_liability_account
from api.logging import Logger
from api.money import round_ore, to_double
from api.public_v1 import service as public_v1
from api.supplier_invoices import service as purchasing
from api.supplier_invoices.rows import insert_rows, update_rows
from api.vat import service as vat

_REPRESENTATION_ACCOUNT = re.compile(r"^607\d$")
_NO_INPUT_VAT = "the supplier charges no Swedish VAT, so there is no input VAT to deduct."
_REPRESENTATION_SV = " ".join(
  (
    "Representation (konto 6070-6079): ingående moms är endast avdragsgill",
    "upp till 300 kr/person (ML 8 kap. 1 §) och kostnaden är inte",
    "inkomstskattemässigt avdragsgill (IL 16 kap. 2 §). Justera bokföringen",
    "manuellt om beloppet överstiger gränsen.",
  )
)
_REPRESENTATION_EN = " ".join(
  (
    "Representation (accounts 6070-6079): input VAT is only deductible up to",
    "SEK 300 per person (ML 8 kap. 1 §) and the cost is not deductible for",
    "income tax (IL 16 kap. 2 §). Adjust the booking by hand if the amount",
    "exceeds the cap.",
  )
)


@dataclass(slots=True)
class CreateSupplierInvoiceResult:
  """`{ ok: true, dryRun: true, preview }`, `{ ok: true, dryRun: false, invoice, items, ... }` or `{ ok: false, code,
  details?, error? }`."""

  ok: bool
  dry_run: bool = False
  preview: dict[str, Any] | None = None
  invoice: dict[str, Any] | None = None
  items: list[dict[str, Any]] = field(default_factory=list)
  registration_journal_entry_id: str | None = None
  payment_journal_entry_id: str | None = None
  expense_claim: dict[str, Any] | None = None
  warnings: list[dict[str, str]] = field(default_factory=list)
  code: str | None = None
  details: Any = None
  error: BaseException | None = None


def _fail(code: str, details: Any = None, error: BaseException | None = None) -> CreateSupplierInvoiceResult:
  return CreateSupplierInvoiceResult(ok=False, code=code, details=details, error=error)


def _invalid(reason: str) -> CreateSupplierInvoiceResult:
  return _fail("SI_CREATE_INVALID_INPUT", {"reason": reason})


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


async def _one(session: AsyncSession, sql: str, **params: Any) -> tuple[dict[str, Any] | None, Any]:
  """`.maybeSingle()`: the first row or None, and the error."""
  result = await attempt(session, sql, params)
  return (pg_row(result.first) if result.first is not None else None), result.error


async def create_supplier_invoice(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Logger, body: dict[str, Any], *, dry_run: bool = False
) -> CreateSupplierInvoiceResult:
  """Register a supplier invoice. With `dry_run` every check runs and the result is the row that would be written, but
  no ankomstnummer is drawn and nothing is written."""
  company = str(company_id)
  paid_privately = body.get("paid_with_private_funds") is True
  body_items: list[dict[str, Any]] = body["items"]

  # Särskild löneskatt (SLP): only lawful on pension premiums (741x), and never together with periodisering.
  if any(item.get("apply_slp") and not slp_lines.is_slp_pension_account(item["account_number"]) for item in body_items):
    return _fail("SI_CREATE_SLP_INVALID_ACCOUNT")
  if any(
    item.get("apply_slp") and (item.get("accrual_period_start") or item.get("accrual_period_end") or item.get("accrual_balance_account")) for item in body_items
  ):
    return _fail("SI_CREATE_SLP_ACCRUAL")

  # A privately paid inbox document: the item's document is the underlag and the item is settled here.
  inbox_item: dict[str, Any] | None = None
  if body.get("inbox_item_id"):
    if not paid_privately:
      return _invalid("inbox_item_id is only accepted with paid_with_private_funds")
    item, item_error = await _one(
      session,
      """SELECT id, document_id, created_supplier_invoice_id, created_journal_entry_id, extracted_data FROM invoice_inbox_items
          WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)""",
      id=str(body["inbox_item_id"]),
      c=company,
    )
    if item_error is not None or item is None:
      return _invalid("inbox_item_id is missing or belongs to another company")
    if item.get("created_supplier_invoice_id") or item.get("created_journal_entry_id"):
      return _invalid("inbox item is already booked")
    inbox_item = {"id": item["id"], "document_id": item.get("document_id"), "extracted_data": item.get("extracted_data")}
  document_id = inbox_item["document_id"] if inbox_item is not None else (str(body["document_id"]) if body.get("document_id") else None)

  if document_id:
    document, document_error = await _one(
      session,
      "SELECT id, journal_entry_id FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
      id=document_id,
      c=company,
    )
    if document_error is not None or document is None or document.get("journal_entry_id"):
      return _invalid("document_id is missing, belongs to another company, or is already linked")
    existing_use = await attempt(
      session,
      "SELECT id FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid) LIMIT 1",
      {"c": company, "d": document_id},
    )
    if existing_use.error is not None:
      log.error("supplier invoice document usage lookup failed", error=str(existing_use.error))
      return _fail("SI_CREATE_FAILED", {"step": "document_lookup"})
    if existing_use.first is not None:
      return _invalid("document_id is already used by a supplier invoice")

  # Supplier, scoped to the company; an archived supplier takes no new invoices.
  supplier, supplier_error = await _one(
    session,
    "SELECT * FROM suppliers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
    id=str(body["supplier_id"]),
    c=company,
  )
  if supplier_error is not None or supplier is None or supplier.get("archived_at"):
    return _fail("SUPPLIER_NOT_FOUND")

  # Bridge to lib/api/schemas.ts at the f55bc8614 pin (platform.delta.03) until purchasing brings this file there: a
  # self-billing invoice (numbered from the company series) is not registered by this port yet, and an omitted
  # due_date is invoice_date + the supplier's default_payment_terms (30 days when unset), the rule the schema states.
  if body.get("is_self_billed"):
    return _invalid("is_self_billed is not supported yet")
  if body.get("due_date") is None:
    from api.common.dates import add_days_iso

    terms = supplier.get("default_payment_terms")
    body = {**body, "due_date": add_days_iso(str(body["invoice_date"]), 30 if terms is None else int(terms))}

  # The treatment is a booking contract: an EU or non-EU supplier defaults to reverse charge, and vat_treatment follows
  # the resolved flag so the two never disagree.
  foreign_supplier = supplier.get("supplier_type") in ("eu_business", "non_eu_business")
  reverse_charge = body["reverse_charge"] if body.get("reverse_charge") is not None else foreign_supplier
  vat_treatment = "reverse_charge" if reverse_charge else (body.get("vat_treatment") or "standard_25")

  if paid_privately and reverse_charge:
    return _invalid("paid_with_private_funds is not supported with reverse_charge")

  has_accrual_items = any(item.get("accrual_period_start") and item.get("accrual_period_end") for item in body_items)
  if has_accrual_items and reverse_charge:
    return _fail("SI_CREATE_ACCRUAL_REVERSE_CHARGE")
  if has_accrual_items and paid_privately:
    return _invalid("periodisering is not supported with paid_with_private_funds")

  settings, _ = await _one(
    session,
    "SELECT accounting_method, defer_invoice_booking, vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)",
    c=company,
  )

  if has_accrual_items and ((settings or {}).get("accounting_method") or "accrual") != "accrual":
    return _invalid("periodisering requires faktureringsmetoden (accrual)")

  # Icke momsregistrerad verksamhet has no deduction right for input VAT (13 kap. ML 2023:200).
  vat_registered = (settings or {}).get("vat_registered") is not False
  if vat_registration.seller_vat_is_cost((settings or {}).get("vat_registered"), reverse_charge) and any(
    _num(item.get("vat_rate")) > 0 or _num(item.get("vat_amount")) > 0 for item in body_items
  ):
    return _invalid("company is not VAT-registered; supplier invoice lines cannot carry moms")

  items: list[dict[str, Any]] = []
  for index, item in enumerate(body_items):
    if item.get("vat_rate") is not None:
      vat_rate: Any = item["vat_rate"]
    else:
      vat_rate = vat.default_vat_rate_for_treatment(vat_treatment) if vat_registered else 0
    has_amount = item.get("amount") is not None
    if has_amount:
      line_total = round_ore(item["amount"])
    else:
      quantity = item["quantity"] if item.get("quantity") is not None else 1
      unit_price = item["unit_price"] if item.get("unit_price") is not None else 0
      line_total = round_ore(to_double(quantity) * to_double(unit_price))
    # A manual VAT override wins over line_total x rate.
    vat_amount_line = round_ore(item["vat_amount"]) if item.get("vat_amount") is not None else round_ore(to_double(line_total) * to_double(vat_rate))
    has_accrual = bool(item.get("accrual_period_start") and item.get("accrual_period_end"))
    items.append(
      {
        "sort_order": index,
        "description": item["description"],
        "quantity": 1 if has_amount else (item["quantity"] if item.get("quantity") is not None else 1),
        "unit": "st" if has_amount else (item.get("unit") or "st"),
        "unit_price": line_total if has_amount else (item["unit_price"] if item.get("unit_price") is not None else 0),
        "line_total": line_total,
        "account_number": item["account_number"],
        "vat_code": item.get("vat_code") or None,
        "vat_rate": vat_rate,
        "vat_amount": vat_amount_line,
        "reverse_charge_rate": (item.get("reverse_charge_rate") if item.get("reverse_charge_rate") is not None else None) if reverse_charge else None,
        "accrual_period_start": item.get("accrual_period_start") if has_accrual else None,
        "accrual_period_end": item.get("accrual_period_end") if has_accrual else None,
        "accrual_balance_account": (
          (item.get("accrual_balance_account") or accruals_accounts.suggest_balance_account("expense", item["account_number"])) if has_accrual else None
        ),
        "dimensions": item.get("dimensions") or {},
        "apply_slp": item.get("apply_slp") is True,
      }
    )

  # Reverse charge: the supplier charges no VAT, the buyer self-assesses; a line rate other than 0 would book phantom
  # ingående moms.
  if reverse_charge:
    offending = next((i for i, it in enumerate(items) if to_double(it["vat_rate"]) != 0), -1)
    if offending != -1:
      return _fail(
        "VALIDATION_ERROR",
        {
          "field": f"items[{offending}].vat_rate",
          "message": "reverse_charge invoices must have vat_rate=0 on every line item: the buyer self-assesses VAT.",
          "attempted_rate": items[offending]["vat_rate"],
          "reverse_charge": True,
        },
      )

  # Exempt (ML 10 kap) and export purchases carry no Swedish moms.
  if not vat.treatment_deducts_input_vat(vat_treatment):
    offending = next((i for i, it in enumerate(items) if to_double(it["vat_rate"]) != 0 or to_double(it["vat_amount"]) != 0), -1)
    if offending != -1:
      return _fail(
        "VALIDATION_ERROR",
        {
          "field": f"items[{offending}].vat_rate",
          "message": f"vat_treatment '{vat_treatment}' invoices must have vat_rate=0 and vat_amount=0 on every line item: {_NO_INPUT_VAT}",
          "attempted_rate": items[offending]["vat_rate"],
          "vat_treatment": vat_treatment,
        },
      )

  subtotal_acc = 0.0
  for it in items:
    subtotal_acc += to_double(it["line_total"])
  vat_acc = 0.0
  for it in items:
    vat_acc += to_double(it["vat_amount"])
  subtotal = round_ore(subtotal_acc)
  vat_amount = round_ore(vat_acc)
  # Reverse charge: the payable total equals the net; VAT is still tracked for the declaration.
  total = round_ore(to_double(subtotal) + (0 if reverse_charge else to_double(vat_amount)))

  # A verifikat dated invoice_date is posted now when the company books at registration or a person paid.
  books_on_registration = booking_mode.books_invoices_on_issue(settings)
  if books_on_registration or paid_privately:
    lock_verdict = await public_v1.check_period_lock(session, company_id, str(body["invoice_date"]))
    if lock_verdict.get("locked"):
      return _fail("PERIOD_LOCKED", {"reason": lock_verdict.get("reason"), "fiscal_period_id": lock_verdict.get("fiscal_period_id")})

  # Entity type drives the credit account for privately paid invoices.
  entity_type: str | None = None
  if paid_privately:
    company_row, _ = await _one(session, "SELECT entity_type FROM companies WHERE id = CAST(:c AS uuid)", c=company)
    if not company_row or not company_row.get("entity_type"):
      return _fail("SI_CREATE_FAILED", {"reason": "company entity_type missing, cannot pick owner account"})
    entity_type = parse_entity_type(company_row["entity_type"])
    if body.get("employee_id"):
      # Checked before the arrival-number sequence is touched: a refused claim must not burn an ankomstnummer.
      employee, _ = await _one(
        session,
        "SELECT id FROM employees WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
        id=str(body["employee_id"]),
        c=company,
      )
      if employee is None:
        return _fail("EMPLOYEE_NOT_FOUND")

  # Resolve the exchange rate BEFORE the arrival-number sequence is touched.
  fx = await supplier_invoice_rate.resolve_supplier_invoice_exchange_rate(
    session, currency=body.get("currency"), invoice_date=str(body["invoice_date"]), supplied_rate=body.get("exchange_rate")
  )
  if not fx.ok or fx.rate is None:
    return _fail("SI_FX_RATE_MISSING", {"currency": fx.currency, "invoice_date": fx.invoiceDate})
  sek = supplier_invoice_rate.supplier_invoice_sek_amounts(fx.rate, subtotal=subtotal, vat_amount=vat_amount, total=total)

  if dry_run:
    return CreateSupplierInvoiceResult(
      ok=True,
      dry_run=True,
      preview={
        "supplier_id": str(body["supplier_id"]),
        "supplier_invoice_number": body["supplier_invoice_number"],
        "invoice_date": str(body["invoice_date"]),
        "due_date": str(body["due_date"]),
        "delivery_date": str(body["delivery_date"]) if body.get("delivery_date") else None,
        "status": "paid" if paid_privately else "registered",
        "currency": fx.rate["currency"],
        "exchange_rate": fx.rate["exchangeRate"],
        "exchange_rate_date": fx.rate["exchangeRateDate"],
        "vat_treatment": vat_treatment,
        "reverse_charge": reverse_charge,
        "subtotal": subtotal,
        "subtotal_sek": sek["subtotal_sek"],
        "vat_amount": vat_amount,
        "vat_amount_sek": sek["vat_amount_sek"],
        "total": total,
        "total_sek": sek["total_sek"],
        "remaining_amount": 0 if paid_privately else total,
        "is_credit_note": False,
        "paid_with_private_funds": paid_privately,
        "document_id": document_id,
        "notes": body.get("notes"),
        "default_dimensions": body.get("default_dimensions") or {},
        "items": items,
        "would_create_registration_journal_entry": books_on_registration or paid_privately,
      },
    )

  # The scan read the supplier's giro or IBAN; a supplier that lacks them takes them now.
  scanned_supplier = ((inbox_item or {}).get("extracted_data") or {}).get("supplier") if isinstance((inbox_item or {}).get("extracted_data"), dict) else None
  if scanned_supplier:
    written = await purchasing.backfill_supplier_payment_details(session, company, str(supplier["id"]), scanned_supplier)
    if written:
      log.info("supplier payment details filled from the scanned invoice", supplierId=supplier["id"], fields=list(written))

  try:
    arrival_num: int | None = await purchasing.get_next_arrival_number(session, company_id)  # type: ignore[arg-type]
    arrival_error: BaseException | None = None
  except Exception as err:  # the RPC's error, as supabase-js returned it
    arrival_num, arrival_error = None, err
  if arrival_error is not None or arrival_num is None:
    log.error("arrival number generation failed", error=str(arrival_error) if arrival_error else "null arrival_number")
    return _fail(
      "SI_CREATE_FAILED",
      {"reason": get_error_message(arrival_error) if arrival_error is not None else "no arrival number", "step": "arrival_number"},
    )

  # Representation (BAS 6070-6079): ingående moms is only deductible up to 300 SEK/person (ML 8 kap. 1 §).
  warnings: list[dict[str, str]] = []
  if not reverse_charge and any(_REPRESENTATION_ACCOUNT.match(i["account_number"]) and to_double(i["vat_amount"]) > 0 for i in items):
    warnings.append(
      {
        "code": "REPRESENTATION_VAT_CAP",
        "message_sv": _REPRESENTATION_SV,
        "message_en": _REPRESENTATION_EN,
      }
    )

  inserted = await insert_rows(
    session,
    "supplier_invoices",
    {
      "user_id": str(user_id),
      "company_id": company,
      "supplier_id": str(body["supplier_id"]),
      "document_id": document_id,
      "arrival_number": arrival_num,
      "supplier_invoice_number": body["supplier_invoice_number"],
      "invoice_date": str(body["invoice_date"]),
      "due_date": str(body["due_date"]),
      "delivery_date": str(body["delivery_date"]) if body.get("delivery_date") else None,
      "status": "paid" if paid_privately else "registered",
      "currency": fx.rate["currency"],
      "exchange_rate": fx.rate["exchangeRate"],
      "exchange_rate_date": fx.rate["exchangeRateDate"],
      "vat_treatment": vat_treatment,
      "reverse_charge": reverse_charge,
      "payment_reference": body.get("payment_reference") or None,
      "paid_with_private_funds": paid_privately,
      "subtotal": subtotal,
      "subtotal_sek": sek["subtotal_sek"],
      "vat_amount": vat_amount,
      "vat_amount_sek": sek["vat_amount_sek"],
      "total": total,
      "total_sek": sek["total_sek"],
      "paid_amount": total if paid_privately else 0,
      "remaining_amount": 0 if paid_privately else total,
      # The out-of-pocket date, else the invoice date: the date the utlägg verifikat and the payment row carry.
      "paid_at": f"{body.get('payment_date') or body['invoice_date']}T12:00:00.000Z" if paid_privately else None,
      "notes": body.get("notes") or None,
      "ore_rounding": body.get("ore_rounding"),
      "default_dimensions": body.get("default_dimensions") or {},
    },
  )
  if inserted.error is not None or inserted.first is None:
    return await _duplicate_or_insert_failure(session, company, log, body, inserted.error)
  invoice = pg_row(inserted.first)
  invoice_id = str(invoice["id"])

  item_inserts = [{"supplier_invoice_id": invoice_id, **item} for item in items]
  inserted_items = await insert_rows(session, "supplier_invoice_items", item_inserts, returning="id, sort_order")
  if inserted_items.error is not None:
    # Nothing is booked yet: remove the parent instead of leaving an orphan.
    await hard_delete_supplier_invoice(session, company, invoice_id, log, "items_insert")
    return _fail("SI_CREATE_FAILED", {"reason": get_error_message(inserted_items.error), "step": "items_insert"})

  registration_journal_entry_id: str | None = None
  payment_journal_entry_id: str | None = None
  expense_claim: dict[str, Any] | None = None

  if paid_privately and entity_type:
    # The invoice IS an utlägg registration with the supplier invoice as its underlag: the claims writer posts the
    # verifikat and the expense_claims row with the invoice's full kontering as the lines.
    payer = "employee" if body.get("employee_id") else "owner"
    liability_account = resolve_expense_liability_account(entity_type, payer)  # type: ignore[arg-type]
    claim_description = build_supplier_description(
      "Faktura", invoice["supplier_invoice_number"], supplier.get("name"), f"(ankomstnr {invoice['arrival_number']})"
    )
    claim_input: dict[str, Any] = {
      "description": claim_description,
      "expense_date": invoice["invoice_date"],
      "amount": total,
      "vat_amount": vat_amount,
      "currency": fx.rate["currency"],
      "expense_account": entries.largest_expense_account(items),
      "lines": entries.build_supplier_invoice_privately_paid_lines(invoice, items, liability_account, claim_description),
    }
    if fx.rate["exchangeRate"] is not None:
      claim_input["exchange_rate"] = fx.rate["exchangeRate"]
    if body.get("employee_id"):
      claim_input["employee_id"] = str(body["employee_id"])
    if payer == "owner":
      claim_input["claimant_name"] = (body.get("claimant_name") or "").strip() or owner_fallback_name(entity_type)
    if document_id:
      claim_input["document_id"] = document_id
    if inbox_item is not None:
      claim_input["inbox_item_id"] = inbox_item["id"]
    try:
      claim_result = await claims_service.register_expense_claim(session, company, user_id, claim_input)
    except Exception as err:
      # The claims service removes its own claim row before rethrowing; the invoice row is ours to remove.
      await hard_delete_supplier_invoice(session, company, invoice_id, log, "expense_claim")
      if is_bookkeeping_error(err):
        return _fail("SI_CREATE_FAILED", error=err)
      log.error("failed to book privately paid supplier invoice as utlägg", error=str(err), invoiceId=invoice_id)  # noqa: TRY400 -- the TS logged the error object
      return _fail("SI_CREATE_FAILED", {"reason": get_error_message(err), "step": "expense_claim"})

    if isinstance(claim_result, claims_service.Failure):
      if claim_result.code == "LINK_WRITE_FAILED":
        # The verifikat is posted and immutable: deleting the invoice now would orphan it.
        log.error("expense claim posted but could not be linked", error=claim_result.detail or claim_result.code, invoiceId=invoice_id)
        return _fail("SI_CREATE_FAILED", {"reason": claim_result.detail or claim_result.code, "step": "expense_claim_link"})
      await hard_delete_supplier_invoice(session, company, invoice_id, log, "expense_claim")
      if claim_result.code == "FISCAL_PERIOD_NOT_FOUND":
        return _fail("SI_CREATE_NO_FISCAL_PERIOD", {"invoice_date": str(body["invoice_date"])})
      if claim_result.code == "EMPLOYEE_NOT_FOUND":
        return _fail("EMPLOYEE_NOT_FOUND")
      if claim_result.code == "INVALID_LINES":
        return _invalid(f"expense claim lines: {claim_result.detail or 'invalid'}")
      log.error("expense claim registration failed", error=claim_result.detail or claim_result.code, invoiceId=invoice_id)
      return _fail("SI_CREATE_FAILED", {"reason": claim_result.code, "step": "expense_claim"})

    claim = claim_result
    expense_claim = {"id": str(claim["id"]), "claimant_name": claim["claimant_name"], "liability_account": claim["liability_account"]}
    if claim.get("journal_entry_id"):
      payment_journal_entry_id = str(claim["journal_entry_id"])
      await update_rows(
        session,
        "supplier_invoices",
        {"payment_journal_entry_id": payment_journal_entry_id},
        "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": invoice_id, "c": company},
      )
      # Mirror the payment in supplier_invoice_payments so AR/AP and payment-history queries stay consistent.
      await insert_rows(
        session,
        "supplier_invoice_payments",
        {
          "user_id": str(user_id),
          "company_id": company,
          "supplier_invoice_id": invoice_id,
          "payment_date": str(body.get("payment_date") or invoice["invoice_date"]),
          "amount": total,
          "currency": invoice["currency"],
          "exchange_rate_difference": 0,
          "journal_entry_id": payment_journal_entry_id,
          "notes": f"Utlägg, betalat privat av {claim['claimant_name']}",
        },
      )
    if inbox_item is not None:
      await update_rows(
        session,
        "invoice_inbox_items",
        {"created_supplier_invoice_id": invoice_id},
        "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": str(inbox_item["id"]), "c": company},
      )
  elif books_on_registration:
    # Faktureringsmetoden: the registration verifikat (debit expense + 2641 / credit 2440) is posted with the row.
    try:
      journal_entry = await entries.create_supplier_invoice_registration_entry(
        session, company, user_id, invoice, item_inserts, supplier.get("supplier_type") or "", supplier.get("name")
      )
      if journal_entry is None:
        # Only when no fiscal period covers invoice_date, before anything was posted.
        await hard_delete_supplier_invoice(session, company, invoice_id, log, "no_fiscal_period")
        return _fail("SI_CREATE_NO_FISCAL_PERIOD", {"invoice_date": str(body["invoice_date"])})
      entry_id = str(journal_entry["id"])
    except Exception as err:
      await _undo_failed_registration(session, company, user_id, log, invoice_id, str(body["invoice_date"]), "registration_journal_entry")
      if is_bookkeeping_error(err):
        return _fail("SI_CREATE_FAILED", error=err)
      log.error("failed to create registration journal entry", error=str(err), invoiceId=invoice_id)  # noqa: TRY400 -- the TS logged the error object
      return _fail("SI_CREATE_FAILED", {"reason": get_error_message(err), "step": "registration_journal_entry"})

    linked = await update_rows(
      session,
      "supplier_invoices",
      {"registration_journal_entry_id": entry_id},
      "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": invoice_id, "c": company},
    )
    if linked.error is not None:
      log.error("registration entry posted but the invoice could not be linked", error=db_message(linked.error), invoiceId=invoice_id, journalEntryId=entry_id)
      await _undo_failed_registration(session, company, user_id, log, invoice_id, str(body["invoice_date"]), "registration_journal_entry_link", entry_id)
      return _fail("SI_CREATE_FAILED", {"step": "registration_journal_entry_link"})
    registration_journal_entry_id = entry_id

    if has_accrual_items:
      # The registration entry is committed (immutable): a schedule failure warns rather than rolls back.
      id_by_sort_order = {row["sort_order"]: str(row["id"]) for row in inserted_items.rows}
      items_with_ids = [{**item, "id": id_by_sort_order.get(item["sort_order"])} for item in item_inserts]
      schedule_result = await accruals_from_invoices.create_schedules_for_supplier_invoice(session, company, user_id, invoice, items_with_ids, entry_id)
      if schedule_result.failed > 0:
        warnings.append(
          {
            "code": "ACCRUAL_SCHEDULE_FAILED",
            "message_sv": "Fakturan bokfördes, men en eller flera periodiseringar kunde inte skapas. Kontrollera under Bokföring → Periodiseringar.",
            "message_en": "The invoice was booked, but one or more accrual schedules could not be created. Check Bookkeeping → Accruals.",
          }
        )

  # The utlägg path links the document inside the claims writer.
  primary_journal_entry_id = payment_journal_entry_id or registration_journal_entry_id
  if document_id and primary_journal_entry_id and not paid_privately:
    try:
      await document_service.link_to_journal_entry(session, company, document_id, primary_journal_entry_id, link_basis_columns("user_created"))
    except Exception as err:
      log.warning(
        "supplier invoice document could not be linked to journal entry", documentId=document_id, journalEntryId=primary_journal_entry_id, error=str(err)
      )
      warnings.append(
        {
          "code": "DOCUMENT_LINK_FAILED",
          "message_sv": "Fakturan registrerades, men underlaget kunde inte kopplas till verifikationen.",
          "message_en": "The invoice was registered, but the document could not be linked to the voucher.",
        }
      )

  registered = {
    **invoice,
    "registration_journal_entry_id": registration_journal_entry_id,
    "payment_journal_entry_id": payment_journal_entry_id or invoice.get("payment_journal_entry_id"),
  }

  try:
    await event_bus.emit(event(SupplierInvoiceRegistered(supplier_invoice=registered, company_id=company, user_id=str(user_id))), session=session)
    if paid_privately:
      await event_bus.emit(
        event(SupplierInvoicePaid(supplier_invoice=registered, payment_amount=total, company_id=company, user_id=str(user_id))), session=session
      )
  except Exception as err:
    log.warning("supplier_invoice.registered event emission failed", error=str(err))

  return CreateSupplierInvoiceResult(
    ok=True,
    invoice=registered,
    items=item_inserts,
    registration_journal_entry_id=registration_journal_entry_id,
    payment_journal_entry_id=payment_journal_entry_id,
    expense_claim=expense_claim,
    warnings=warnings,
  )


async def _duplicate_or_insert_failure(session: AsyncSession, company: str, log: Logger, body: dict[str, Any], error: Any) -> CreateSupplierInvoiceResult:
  """The insert failed. The unique index on (company_id, supplier_id, supplier_invoice_number) gets its own code with
  the existing row, and its credit note when it was credited."""
  code = sqlstate(error)
  message = db_message(error) if error is not None else ""
  if not (code == "23505" and "idx_supplier_invoices_company_supplier_number" in (message or "")):
    log.error("supplier invoice insert failed", error=message, pgCode=code)
    return _fail("SI_CREATE_FAILED", {"reason": get_error_message(error) or "unknown", "pg_code": code})

  existing, _ = await _one(
    session,
    """SELECT id, supplier_invoice_number, status FROM supplier_invoices
        WHERE company_id = CAST(:c AS uuid) AND supplier_id = CAST(CAST(:s AS text) AS uuid) AND supplier_invoice_number = :n""",
    c=company,
    s=str(body["supplier_id"]),
    n=body["supplier_invoice_number"],
  )
  credit_note_id: str | None = None
  if existing is not None and existing.get("status") == "credited":
    credit_note, _ = await _one(
      session,
      "SELECT id FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:id AS uuid) AND is_credit_note = true",
      c=company,
      id=str(existing["id"]),
    )
    credit_note_id = str(credit_note["id"]) if credit_note else None

  return _fail(
    "SI_CREATE_DUPLICATE_INVOICE_NUMBER",
    {
      "supplier_id": str(body["supplier_id"]),
      "supplier_invoice_number": body["supplier_invoice_number"],
      "existing": (
        {
          "id": existing["id"],
          "supplier_invoice_number": existing["supplier_invoice_number"],
          "status": existing["status"],
          "credit_note_id": credit_note_id,
        }
        if existing is not None
        else None
      ),
    },
  )


async def hard_delete_supplier_invoice(session: AsyncSession, company: str, invoice_id: str, log: Logger, reason: str) -> None:
  """Remove an invoice that never reached the books (no verifikat exists)."""
  await attempt(session, "DELETE FROM supplier_invoice_items WHERE supplier_invoice_id = CAST(:id AS uuid)", {"id": invoice_id})
  result = await attempt(
    session, "DELETE FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": invoice_id, "c": company}
  )
  if result.error is not None:
    log.error("supplier invoice rollback failed, orphan row", error=db_message(result.error), invoiceId=invoice_id, rollbackReason=reason)
  else:
    log.warning("supplier invoice rolled back (nothing was booked)", invoiceId=invoice_id, rollbackReason=reason)


async def _undo_failed_registration(
  session: AsyncSession, company: str, user_id: Any, log: Logger, invoice_id: str, invoice_date: str, reason: str, known_entry_id: str | None = None
) -> None:
  """Undo a registration whose booking step failed: a posted registration entry is stornoed and the invoice kept as
  `reversed` (BFL 5 kap 5 §), otherwise nothing was booked and the row is removed."""
  entry_id = known_entry_id
  if not entry_id:
    posted, _ = await _one(
      session,
      """SELECT id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND source_type = 'supplier_invoice_registered'
          AND source_id = CAST(:id AS uuid) AND status = 'posted' LIMIT 1""",
      c=company,
      id=invoice_id,
    )
    entry_id = str(posted["id"]) if posted else None

  if not entry_id:
    await hard_delete_supplier_invoice(session, company, invoice_id, log, reason)
    return

  try:
    await engine.reverse_entry(session, company, user_id, entry_id, invoice_date)
  except Exception as err:
    # The verifikat is still live: the invoice stays as it is and points at its verifikat for whoever reconciles it.
    log.error("storno of the registration entry failed, manual reconciliation required", error=str(err), invoiceId=invoice_id, journalEntryId=entry_id)  # noqa: TRY400 -- the TS logged the error object
    await update_rows(
      session,
      "supplier_invoices",
      {"registration_journal_entry_id": entry_id},
      "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": invoice_id, "c": company},
    )
    return
  result = await attempt(
    session,
    "UPDATE supplier_invoices SET status = 'reversed', reversed_at = now() WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": invoice_id, "c": company},
  )
  if result.error is not None:
    log.error(
      "supplier invoice soft-rollback failed, manual reconciliation required", error=db_message(result.error), invoiceId=invoice_id, rollbackReason=reason
    )
  else:
    log.warning("supplier invoice rolled back (status=reversed)", invoiceId=invoice_id, rollbackReason=reason)
