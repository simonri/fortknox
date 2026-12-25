"""Registering a supplier invoice (leverantörsfaktura): port of src/lib/supplier-invoices/create.ts (ported early by
purchasing.api.01 for POST /supplier-invoices).

The one implementation behind every door that creates one from a request body (the dashboard route and the v1 REST
route). Returns a result instead of an HTTP response so the doors keep their own error envelopes while sharing the
codes. Owner functions are called through their modules so a test can stand in for them, as the TS tests mocked them.

At f55bc8614. The payee comparison (banking.api.17), the superseded staged conversions (agent.api.24) and the inbox
decision log (agent.api.26) are their owners' behaving stubs.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as accounts
from api.accounts.ops import attempt, db_message, sqlstate
from api.agent import service as agent
from api.bookkeeping import (
  accruals_accounts,
  accruals_from_invoices,
  accrued_cost_guard,
  booking_mode,
  chart_vat_treatments,
  document_service,
  posting_port,
  slp_lines,
  vat_registration,
)
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.gross_split import net_vat
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import AccountsNotInChartError, is_bookkeeping_error, link_basis_columns
from api.bookkeeping.supplier_invoice_business_events import supplier_invoice_storno_business_event
from api.bookkeeping.supplier_invoice_description import build_supplier_description
from api.bookkeeping.supplier_invoice_registration_lines import rate_for_stored_row_vat, supplier_invoice_reverse_charge_account_conflict
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.zod import js_trim
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.companies.entity_type import parse_entity_type
from api.currency import supplier_invoice_rate
from api.currency.currency_utils import is_ledger_currency
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD, item_stage, with_document_hold
from api.events.bus import event_bus
from api.events.types import SupplierInvoicePaid, SupplierInvoiceRegistered, event
from api.expenses import claims_service
from api.expenses.payer import owner_fallback_name, resolve_expense_liability_account
from api.logging import Logger
from api.money import round_ore, sum_ore, to_double
from api.public_v1 import service as public_v1
from api.supplier_invoices import released_underlag
from api.supplier_invoices import service as purchasing
from api.supplier_invoices.due_date import resolve_supplier_invoice_due_date
from api.supplier_invoices.duplicate_lookup import read_duplicate_number_holder
from api.supplier_invoices.payment_details_backfill import inbox_stated_payment_details
from api.supplier_invoices.rows import insert_rows, update_rows
from api.supplier_invoices.self_billing import archive as self_billing_archive
from api.supplier_invoices.self_billing.snapshot import SelfBillingSnapshot, build_self_billing_snapshot
from api.suppliers.default_dimensions import invoice_default_dimensions
from api.transactions.payments import payee_registration
from api.vat import service as vat
from api.vat.document_vat import allocate_document_vat

_REPRESENTATION_ACCOUNT = re.compile(r"^607\d$")
_NO_INPUT_VAT = "the supplier charges no Swedish VAT, so there is no input VAT to deduct."
_REPRESENTATION_SV = " ".join(
  (
    "Representation (konto 6070-6079): ingående moms är avdragsgill på ett",
    "underlag om högst 300 kr exkl. moms per person och tillfälle",
    "(ML 13 kap. 24-25 §§), och en måltid är inte avdragsgill vid",
    "inkomstbeskattningen (IL 16 kap. 2 §). Justera momsraden manuellt om",
    "underlaget överstiger gränsen.",
  )
)
_REPRESENTATION_EN = " ".join(
  (
    "Representation (accounts 6070-6079): input VAT is deductible on a base",
    "of at most SEK 300 excl. VAT per person and occasion (ML 13 kap.",
    "24-25 §§), and a meal is not deductible for income tax (IL 16 kap. 2 §).",
    "Adjust the VAT line by hand if the base exceeds the cap.",
  )
)
_REGISTER_ONLY_MESSAGES = {
  "self_billed": "A self-billing invoice is issued with its SF number at registration: it needs suppliers:write.",
  "verifikat": ("This registration posts a verifikat (faktureringsmetoden without deferred booking, or paid with private funds): it needs suppliers:write."),
}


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


def _invalid(reason: str, **extra: Any) -> CreateSupplierInvoiceResult:
  """A refusal with its stable reason; common.structured_errors.SI_CREATE_INVALID_INPUT_REASONS holds the sentence of each."""
  return _fail("SI_CREATE_INVALID_INPUT", {"reason": reason, **extra})


def resolve_supplier_invoice_reverse_charge(supplier_type: str | None, body: Mapping[str, Any]) -> tuple[bool, str]:
  """resolveSupplierInvoiceReverseCharge: the invoice's reverse-charge flag and its vat_treatment, for every door that
  registers one. Without a stated flag an EU or non-EU supplier defaults to reverse charge (ML 16 kap 6 §), and so does a
  stated treatment of reverse_charge; the treatment then follows the flag, so the two never disagree."""
  foreign_supplier = supplier_type in ("eu_business", "non_eu_business")
  stated = body.get("reverse_charge")
  reverse_charge = bool(stated) if stated is not None else foreign_supplier or body.get("vat_treatment") == "reverse_charge"
  if reverse_charge:
    return True, "reverse_charge"
  treatment = body.get("vat_treatment")
  return False, treatment if treatment is not None else "standard_25"


def reverse_charge_kind_refusal(supplier_type: str | None, reverse_charge: bool, kind: str | None) -> CreateSupplierInvoiceResult | None:
  """resolveSupplierInvoiceReverseChargeKind's refusal: goods or services (crm#1323) is only a choice on an EU supplier's
  reverse-charge invoice, so a kind anywhere else is refused rather than ignored. None passes `kind` on as stated."""
  if kind is None:
    return None
  if not reverse_charge:
    return _invalid("reverse_charge_kind_without_reverse_charge")
  if supplier_type != "eu_business":
    return _invalid("reverse_charge_kind_not_eu_supplier")
  return None


def reverse_charge_line_rate_refusal(reverse_charge: bool, items: Sequence[Mapping[str, Any]]) -> CreateSupplierInvoiceResult | None:
  """Reverse charge: the supplier charges no Swedish VAT, the buyer self-assesses; a line rate other than 0 would book a
  phantom ingående moms in rutor 30 / 48."""
  if not reverse_charge:
    return None
  offending = next((i for i, it in enumerate(items) if to_double(it["vat_rate"]) != 0), -1)
  if offending == -1:
    return None
  return _fail(
    "VALIDATION_ERROR",
    {
      "field": f"items[{offending}].vat_rate",
      "message": "reverse_charge invoices must have vat_rate=0 on every line item: the buyer self-assesses VAT.",
      "attempted_rate": items[offending]["vat_rate"],
      "reverse_charge": True,
    },
  )


def reverse_charge_account_refusal(
  reverse_charge: bool, items: Sequence[Mapping[str, Any]], chart: chart_vat_treatments.ChartVatTreatments | None
) -> CreateSupplierInvoiceResult | None:
  """The refusal of a reverse-charge invoice with a line on a cost account that cannot take the reverse charge (the basis
  pair beside it would declare the purchase in two boxes), by the company's momskoder. Every door that stores lines asks
  it before anything is written, also where the verifikat is booked later: the builders never refuse."""
  if not reverse_charge or chart is None:
    return None
  refused = supplier_invoice_reverse_charge_account_conflict(items, chart)
  if refused is None:
    return None
  conflict = refused["conflict"]
  details: dict[str, Any] = {
    "field": f"items[{refused['index']}].account_number",
    "account_number": refused["account"],
    "reason": conflict["reason"],
  }
  if conflict["reason"] == "other_box":
    details["account_box"] = conflict["box"]
  return _fail("SI_REVERSE_CHARGE_ACCOUNT", details)


def supplier_invoice_payable_total(subtotal: Any, vat_amount: Any, reverse_charge: bool) -> Any:
  """What the company owes the supplier. Reverse charge: the supplier never invoices VAT, so the payable is the net; the
  VAT is still tracked (vat_amount) for the declaration."""
  return round_ore(to_double(subtotal) + (0 if reverse_charge else to_double(vat_amount)))


def self_billing_unsupported_reason(body: Mapping[str, Any], reverse_charge: bool, vat_treatment: str) -> str | None:
  """Why a self-billing invoice cannot be issued from this body, or None: what the document cannot lawfully carry yet
  (reverse charge, another currency, a treatment without Swedish VAT: ML 17 kap 24 and 29 §§), and an underlag or a private
  payment (a self-billing invoice is our document and a payable)."""
  if reverse_charge:
    return "reverse_charge"
  if body.get("currency") and not is_ledger_currency(body["currency"]):
    return "currency"
  if not vat.treatment_deducts_input_vat(vat_treatment):
    return "vat_treatment"
  return next((key for key in ("document_id", "inbox_item_id", "paid_with_private_funds") if body.get(key)), None)


def _register_only_refusal(reason: Literal["posts_verifikat", "paid_privately", "self_billed"]) -> CreateSupplierInvoiceResult:
  """The refusal a register-only caller (suppliers:register) gets for a registration that posts or issues something."""
  message = _REGISTER_ONLY_MESSAGES["self_billed" if reason == "self_billed" else "verifikat"]
  return _fail("INSUFFICIENT_SCOPE", {"required_scope": "suppliers:write", "reason": reason, "message": message})


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


async def _one(session: AsyncSession, sql: str, **params: Any) -> tuple[dict[str, Any] | None, Any]:
  """`.maybeSingle()`: the first row or None, and the error."""
  result = await attempt(session, sql, params)
  return (pg_row(result.first) if result.first is not None else None), result.error


async def create_supplier_invoice(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, log: Logger, body: dict[str, Any], *, dry_run: bool = False, register_only: bool = False
) -> CreateSupplierInvoiceResult:
  """Register a supplier invoice. With `dry_run` every check runs and the result is the row that would be written, but
  no ankomstnummer is drawn and nothing is written. `register_only`: the caller may only register what posts nothing
  (suppliers:register, crm#1548); a registration that would post a verifikat, a private payment or a självfaktura is
  refused before any write, sequence number or document link."""
  company = str(company_id)
  paid_privately = body.get("paid_with_private_funds") is True
  body_items: list[dict[str, Any]] = body["items"]
  if register_only:
    if body.get("is_self_billed"):
      return _register_only_refusal("self_billed")
    if paid_privately:
      return _register_only_refusal("paid_privately")

  # Särskild löneskatt (SLP): only lawful on pension premiums (741x), and never together with periodisering.
  if any(item.get("apply_slp") and not slp_lines.is_slp_pension_account(item["account_number"]) for item in body_items):
    return _fail("SI_CREATE_SLP_INVALID_ACCOUNT")
  if any(
    item.get("apply_slp") and (item.get("accrual_period_start") or item.get("accrual_period_end") or item.get("accrual_balance_account")) for item in body_items
  ):
    return _fail("SI_CREATE_SLP_ACCRUAL")

  # A självfaktura is our own document and a payable: refused with an underlag, an inbox item or a private payment before
  # any of them is read (the treatment rules follow once the supplier is known).
  if body.get("is_self_billed") and (early := self_billing_unsupported_reason(body, False, "standard_25")):
    return _fail("SI_SELF_BILL_UNSUPPORTED", {"reason": early})

  # A privately paid inbox document: the item's document is the underlag and the item is settled here.
  inbox_item: dict[str, Any] | None = None
  if body.get("inbox_item_id"):
    if not paid_privately:
      return _invalid("inbox_item_requires_private_payment")
    item, item_error = await _one(
      session,
      f"""SELECT id, document_id, created_supplier_invoice_id, created_journal_entry_id, extracted_data, {INBOX_ITEM_DOCUMENT_HOLD}
           FROM invoice_inbox_items
          WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)""",
      id=str(body["inbox_item_id"]),
      c=company,
    )
    if item_error is not None or item is None:
      return _invalid("inbox_item_not_found")
    if item_stage(with_document_hold(item)) == "booked":
      return _invalid("inbox_item_already_booked")
    # The other half of this purchase is booked already: an utlägg of this one books it twice.
    pair_booked = await agent.refuse_when_pair_booked(session, company_id, item["id"])
    if pair_booked is not None:
      return _fail(pair_booked["code"], {**(pair_booked.get("details") or {}), "reason": pair_booked["message_sv"]})
    inbox_item = {"id": item["id"], "document_id": item.get("document_id"), "extracted_data": item.get("extracted_data")}
  document_id = inbox_item["document_id"] if inbox_item is not None else (str(body["document_id"]) if body.get("document_id") else None)

  # The model's original reading of the inbox underlag, before anything is written.
  extraction_snapshot = await agent.snapshot_inbox_extraction(session, company_id, inbox_item) if inbox_item is not None and not dry_run else None

  # The document is free, or it is the underlag of an invoice that was credited (or reversed): released, and the new
  # registration gets its own copy when the old verifikat keeps the document (released_underlag.py). An utlägg links its
  # document inside the claims writer, which takes no copy, so it still needs a document nothing holds.
  copy_underlag = False
  if document_id:
    try:
      async with session.begin_nested():
        usable = await released_underlag.document_for_registration(session, company, str(document_id))
    except DBAPIError as err:
      log.error("supplier invoice document usage lookup failed", error=str(err))  # noqa: TRY400 -- the TS logged the error object
      return _fail("SI_CREATE_FAILED", {"step": "document_lookup"})
    if usable.reason is not None:
      return _invalid(usable.reason)
    if usable.copy and paid_privately:
      return _invalid("document_unavailable")
    copy_underlag = usable.copy

  # Supplier, scoped to the company; an archived supplier takes no new invoices.
  supplier, supplier_error = await _one(
    session,
    "SELECT * FROM suppliers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
    id=str(body["supplier_id"]),
    c=company,
  )
  if supplier_error is not None or supplier is None or supplier.get("archived_at"):
    return _fail("SUPPLIER_NOT_FOUND")

  # The bag the request sent ({} included), else the supplier's default (accounted#144).
  default_dimensions = invoice_default_dimensions(body.get("default_dimensions"), supplier)

  supplier_type = supplier.get("supplier_type") or ""
  reverse_charge, vat_treatment = resolve_supplier_invoice_reverse_charge(supplier_type, body)
  reverse_charge_kind: str | None = body.get("reverse_charge_kind")
  kind_refusal = reverse_charge_kind_refusal(supplier_type, reverse_charge, reverse_charge_kind)
  if kind_refusal is not None:
    return kind_refusal

  # Självfaktura (crm#1367): only one we can make lawfully, under an agreement from the body or the supplier card (ML
  # 2023:200 17 kap 15 § p.1).
  self_billed = body.get("is_self_billed") is True
  self_billing_agreement_ref: str | None = None
  if self_billed:
    unsupported = self_billing_unsupported_reason(body, reverse_charge, vat_treatment)
    if unsupported:
      return _fail("SI_SELF_BILL_UNSUPPORTED", {"reason": unsupported})
    self_billing_agreement_ref = js_trim(body.get("self_billing_agreement_ref") or "") or js_trim(supplier.get("self_billing_agreement_ref") or "") or None
    if self_billing_agreement_ref is None:
      return _fail("SI_SELF_BILL_AGREEMENT_MISSING", {"supplier_id": str(body["supplier_id"])})
  # A self-billing invoice's number is the database's (assign_self_billing_number), never supplied.
  supplier_invoice_number = None if self_billed else body.get("supplier_invoice_number")

  invoice_date = str(body["invoice_date"])
  due_date = resolve_supplier_invoice_due_date(body.get("due_date"), invoice_date, supplier.get("default_payment_terms"))
  delivery_date = str(body["delivery_date"]) if body.get("delivery_date") else None

  has_accrual_items = any(item.get("accrual_period_start") and item.get("accrual_period_end") for item in body_items)
  if has_accrual_items and reverse_charge:
    return _fail("SI_CREATE_ACCRUAL_REVERSE_CHARGE")
  if has_accrual_items and paid_privately:
    return _invalid("accrual_with_private_payment")

  settings, settings_error = await _one(
    session,
    "SELECT accounting_method, defer_invoice_booking, vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)",
    c=company,
  )
  # Fail closed (accounted#58): the method decides whether the registration books now, and vat_registered whether 2641 may
  # be booked.
  method = check_accounting_method(SettingsRead(settings, settings_error))
  if not method.ok or method.code is not None:
    log.error("supplier invoice create refused: accounting method unavailable", error=str(method.error))
    return _fail(method.code or "SETTINGS_ACCOUNTING_METHOD_MISSING", method.details)

  if has_accrual_items and method.accounting_method != "accrual":
    return _invalid("accrual_requires_accrual_method")

  # Icke momsregistrerad verksamhet has no deduction right for input VAT (13 kap. ML 2023:200).
  vat_registered = (settings or {}).get("vat_registered") is not False
  if vat_registration.seller_vat_is_cost((settings or {}).get("vat_registered"), reverse_charge) and any(
    _num(item.get("vat_rate")) > 0 or _num(item.get("vat_amount")) > 0 for item in body_items
  ):
    return _invalid("vat_on_non_vat_registered")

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
    # A manual VAT override wins; the other lines get their share of the document's VAT per rate below.
    vat_amount_line = round_ore(item["vat_amount"] if item.get("vat_amount") is not None else net_vat(to_double(line_total), to_double(vat_rate)))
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
          (
            item.get("accrual_balance_account")
            or accruals_accounts.suggest_expense_balance_account(item["account_number"], str(item["accrual_period_end"]), invoice_date)
          )
          if has_accrual
          else None
        ),
        "dimensions": item.get("dimensions") or {},
        "apply_slp": item.get("apply_slp") is True,
      }
    )

  rate_refusal = reverse_charge_line_rate_refusal(reverse_charge, items)
  if rate_refusal is not None:
    return rate_refusal
  account_refusal = reverse_charge_account_refusal(
    reverse_charge, items, await chart_vat_treatments.fetch_chart_vat_treatments(session, company_id) if reverse_charge else None
  )
  if account_refusal is not None:
    return account_refusal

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

  # VAT per rate as the document has it: the VAT on the summed base, or the figure the caller read off the document
  # (vat_breakdown), spread back onto the lines so they sum to it (crm#1367).
  document_vat = allocate_document_vat(
    [
      {"lineTotal": it["line_total"], "rate": it["vat_rate"], "overrideVat": it["vat_amount"] if source.get("vat_amount") is not None else None}
      for it, source in zip(items, body_items, strict=True)
    ],
    [{"rate": entry["vat_rate"], "vatAmount": entry["vat_amount"]} for entry in body["vat_breakdown"]] if body.get("vat_breakdown") is not None else None,
  )
  if not document_vat.ok:
    return _fail(document_vat.code or "VAT_BREAKDOWN_MISMATCH", document_vat.details)
  for it, line_vat in zip(items, document_vat.line_vat, strict=True):
    it["vat_amount"] = round_ore(line_vat)
    if rate_for_stored_row_vat(to_double(it["line_total"]), to_double(it["vat_rate"]), line_vat) == 0:
      it["vat_rate"] = 0

  subtotal_acc = 0.0
  for it in items:
    subtotal_acc += to_double(it["line_total"])
  vat_acc = 0.0
  for it in items:
    vat_acc += to_double(it["vat_amount"])
  subtotal = round_ore(subtotal_acc)
  vat_amount = round_ore(vat_acc)
  total = supplier_invoice_payable_total(subtotal, vat_amount, reverse_charge)

  # The parties as they are today, frozen on the row; checked before an ankomstnummer or a self-billing number is drawn.
  self_billing_snapshot: SelfBillingSnapshot | None = None
  if self_billing_agreement_ref is not None:
    buyer, buyer_error = await _one(
      session,
      """SELECT company_name, org_number, vat_number, address_line1, address_line2, postal_code, city, country, self_billing_acceptance_text
           FROM company_settings WHERE company_id = CAST(:c AS uuid)""",
      c=company,
    )
    if buyer_error is not None or buyer is None:
      log.error("self-billing: company settings read failed", error=db_message(buyer_error) if buyer_error is not None else "no settings row")
      return _fail("SI_CREATE_FAILED", {"step": "self_billing_company"})
    built = build_self_billing_snapshot(
      supplier=supplier,
      company=buyer,
      agreement_ref=self_billing_agreement_ref,
      charges_vat=any(to_double(it["vat_rate"]) > 0 or to_double(it["vat_amount"]) != 0 for it in items),
    )
    if built.snapshot is None:
      return _fail("SI_SELF_BILL_PARTY_INCOMPLETE", {"missing": built.missing})
    self_billing_snapshot = built.snapshot

  # A verifikat is posted now when the invoice books at registration (faktureringsmetoden, or an EU goods acquisition
  # under kontantmetoden), dated by supplier_invoice_registration_date, or a person paid (the utlägg verifikat, dated
  # invoice_date). Answer a locked date with a structured PERIOD_LOCKED; the triggers stay authoritative.
  dated = {"invoice_date": invoice_date, "delivery_date": delivery_date, "reverse_charge": reverse_charge, "reverse_charge_kind": reverse_charge_kind}
  books_on_registration = booking_mode.supplier_invoice_books_on_registration(settings, dated, supplier_type)
  registration_date = booking_mode.supplier_invoice_registration_date(dated, supplier_type)
  if register_only and books_on_registration:
    return _register_only_refusal("posts_verifikat")
  if books_on_registration or paid_privately:
    lock_verdict = await public_v1.check_period_lock(session, company_id, invoice_date if paid_privately else registration_date)
    if lock_verdict.get("locked"):
      return _fail("PERIOD_LOCKED", {"reason": lock_verdict.get("reason"), "fiscal_period_id": lock_verdict.get("fiscal_period_id")})
  # An upplupen kostnad (29xx line) books its months right after the registration: its month-ends are checked before an
  # ankomstnummer is drawn (the registration builder checks them again for every door).
  if books_on_registration and has_accrual_items:
    try:
      await accrued_cost_guard.assert_accrued_cost_lines_bookable(session, company_id, invoice_date, items)
    except Exception as err:
      if is_bookkeeping_error(err):
        return _fail("SI_CREATE_FAILED", error=err)
      raise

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
    # The verifikat the commit would post, from the commit's own builders, its accounts judged as the engine judges them
    # when it posts (crm#1536).
    planned = await preview_registration_verifikat(
      session,
      company_id,
      log,
      header={
        "id": "",
        # Drawn at registration; the builders read it only for line text.
        "arrival_number": None,
        "supplier_invoice_number": supplier_invoice_number,
        "is_self_billed": self_billed,
        **dated,
        "currency": fx.rate["currency"],
        "exchange_rate": fx.rate["exchangeRate"],
        "vat_treatment": vat_treatment,
        "default_dimensions": default_dimensions,
        "total": total,
      },
      items=items,
      supplier_type=supplier_type,
      supplier_name=supplier.get("name"),
      entity_type=entity_type,
      body=body,
      books_on_registration=books_on_registration,
      paid_privately=paid_privately,
      total=total,
      vat_amount=vat_amount,
      document_id=document_id,
      inbox_item_id=inbox_item["id"] if inbox_item is not None else None,
    )
    if isinstance(planned, CreateSupplierInvoiceResult):
      return planned
    return CreateSupplierInvoiceResult(
      ok=True,
      dry_run=True,
      preview={
        "supplier_id": str(body["supplier_id"]),
        "supplier_invoice_number": supplier_invoice_number,
        "is_self_billed": self_billed,
        "self_billing_number": None,
        "self_billing_agreement_ref": self_billing_agreement_ref,
        "invoice_date": invoice_date,
        "due_date": due_date,
        "delivery_date": delivery_date,
        "status": "paid" if paid_privately else "registered",
        "currency": fx.rate["currency"],
        "exchange_rate": fx.rate["exchangeRate"],
        "exchange_rate_date": fx.rate["exchangeRateDate"],
        "vat_treatment": vat_treatment,
        "reverse_charge": reverse_charge,
        "reverse_charge_kind": reverse_charge_kind,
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
        "default_dimensions": default_dimensions,
        "items": items,
        "vat_by_rate": document_vat.by_rate,
        "would_create_registration_journal_entry": books_on_registration or paid_privately,
        "verifikat": planned["verifikat"],
      },
    )

  # The scan read the supplier's giro or IBAN; a supplier that lacks them takes them now, so the invoice can go into a
  # betalfil. Compared with the card first: an account the card does not have is an alert, and the card stays as it is until
  # a person approves the new one.
  scanned_supplier = inbox_stated_payment_details(inbox_item["extracted_data"] if inbox_item is not None else None)
  payee = await payee_registration.assess_registered_payee(session, company, str(supplier["id"]), scanned_supplier)
  if payee["alert"] is not None:
    log.info("supplier invoice states bank details the supplier card lacks", supplierId=supplier["id"], alert=payee["alert"])
  if scanned_supplier is not None and payee["backfill"]:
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

  # Representation (BAS 6070-6079): ingående moms is deductible on a base of at most 300 SEK excl. moms per person and
  # occasion (ML 2023:200 13 kap. 24-25 §§), and a meal lost its income-tax deduction in 2017 (IL 16 kap. 2 §).
  warnings: list[dict[str, str]] = []
  # Only an invoice someone will pay: a privately paid one is settled here.
  if payee["alert"] is not None and not paid_privately:
    warnings.append(payee_registration.payee_alert_warning(payee["alert"]))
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
      "supplier_invoice_number": supplier_invoice_number,
      "is_self_billed": self_billed,
      "self_billing_agreement_ref": self_billing_agreement_ref,
      "self_billing_snapshot": self_billing_snapshot,
      "invoice_date": invoice_date,
      "due_date": due_date,
      "delivery_date": delivery_date,
      "status": "paid" if paid_privately else "registered",
      "currency": fx.rate["currency"],
      "exchange_rate": fx.rate["exchangeRate"],
      "exchange_rate_date": fx.rate["exchangeRateDate"],
      "vat_treatment": vat_treatment,
      "reverse_charge": reverse_charge,
      "reverse_charge_kind": reverse_charge_kind,
      "payment_reference": body.get("payment_reference") or None,
      # What the document itself says to pay to, validated: a payment compares it with the supplier card.
      **payee["stated"],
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
      "default_dimensions": default_dimensions,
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
    try:
      claim_input = await _privately_paid_claim_input(
        session,
        company_id,
        header=invoice,
        items=items,
        supplier_type=supplier_type,
        entity_type=entity_type,
        body=body,
        description=build_supplier_description("Faktura", invoice["supplier_invoice_number"], supplier.get("name"), f"(ankomstnr {invoice['arrival_number']})"),
        total=total,
        vat_amount=vat_amount,
        document_id=document_id,
        inbox_item_id=inbox_item["id"] if inbox_item is not None else None,
      )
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
      failure = _privately_paid_claim_failure(claim_result, invoice_date)
      if failure.code == "SI_CREATE_FAILED":
        log.error("expense claim registration failed", error=claim_result.detail or claim_result.code, invoiceId=invoice_id)
      return failure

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
      recorded = await insert_rows(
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
          # Registered as paid privately in the same act that booked the claim.
          **link_basis_columns("user_created"),
        },
        returning="id",
      )
      if recorded.error is not None or recorded.first is None:
        # The claim's verifikat is the payment and it stands; the row is what the reversal and the kontantmetod cut-off
        # read, so it must be seen.
        reason = db_message(recorded.error) if recorded.error is not None else "no_row_returned"
        log.error("privately paid invoice: payment row not written", error=reason, invoiceId=invoice_id)
    if inbox_item is not None:
      await update_rows(
        session,
        "invoice_inbox_items",
        {"created_supplier_invoice_id": invoice_id},
        "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": str(inbox_item["id"]), "c": company},
      )
      await agent.reject_superseded_inbox_conversions(session, company_id, inbox_item["id"], invoice_id)
  elif books_on_registration:
    # Faktureringsmetoden: the registration verifikat (debit expense + 2641 / credit 2440) is posted with the row.
    try:
      journal_entry = await entries.create_supplier_invoice_registration_entry(
        session,
        company,
        user_id,
        invoice,
        item_inserts,
        supplier_type,
        supplier.get("name"),
        # The posting port's event, while POSTING_EVENTS is on: the person (or the approved operation) registered it.
        lambda: {"link_basis": link_basis_columns("user_created")},
      )
      if journal_entry is None:
        # Only when no fiscal period covers invoice_date, before anything was posted.
        await hard_delete_supplier_invoice(session, company, invoice_id, log, "no_fiscal_period")
        return _fail("SI_CREATE_NO_FISCAL_PERIOD", {"invoice_date": str(body["invoice_date"])})
      entry_id = str(journal_entry["id"])
    except Exception as err:
      await _undo_failed_registration(session, company, user_id, log, invoice_id, registration_date, "registration_journal_entry")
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
      await _undo_failed_registration(session, company, user_id, log, invoice_id, registration_date, "registration_journal_entry_link", entry_id)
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
      if schedule_result.releases_failed > 0:
        warnings.append({**accruals_from_invoices.ACCRUAL_RELEASE_FAILED_WARNING})

  # The utlägg path links the document inside the claims writer.
  primary_journal_entry_id = payment_journal_entry_id or registration_journal_entry_id
  # A released underlag the old verifikat keeps: the invoice's own copy, on its verifikat now or anchored by its booking
  # later.
  copied_document_id: str | None = None
  if document_id and copy_underlag and not paid_privately:
    try:
      async with session.begin_nested():
        copied_document_id = await released_underlag.copy_released_underlag(
          session,
          company,
          user_id,
          source_document_id=str(document_id),
          supplier_invoice_id=invoice_id,
          journal_entry_id=primary_journal_entry_id,
        )
    except Exception as err:
      log.warning("supplier invoice got no copy of its released underlag", documentId=document_id, journalEntryId=primary_journal_entry_id, error=str(err))
      warnings.append({**released_underlag.RELEASED_UNDERLAG_COPY_FAILED_WARNING})
  elif document_id and primary_journal_entry_id and not paid_privately:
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

  # The self-billing invoice's document: made from the stored row (its number came from the insert) and archived as the
  # verifikat's underlag.
  self_billing_document_id: str | None = None
  if self_billing_snapshot is not None:
    self_billing_document_id = await self_billing_archive.archive_self_billing_document(
      session,
      company_id,
      user_id,
      log,
      supplier_invoice_id=invoice_id,
      invoice={
        "supplier_invoice_number": invoice["supplier_invoice_number"],
        "invoice_date": invoice["invoice_date"],
        "due_date": invoice["due_date"],
        "delivery_date": invoice.get("delivery_date"),
        "currency": invoice["currency"],
        "subtotal": subtotal,
        "vat_amount": vat_amount,
        "total": total,
        "is_credit_note": False,
      },
      items=items,
      snapshot=self_billing_snapshot,
      journal_entry_id=registration_journal_entry_id,
    )
    if self_billing_document_id is None:
      warnings.append({**self_billing_archive.SELF_BILL_DOCUMENT_ARCHIVE_FAILED_WARNING})

  registered = {
    **invoice,
    "registration_journal_entry_id": registration_journal_entry_id,
    "payment_journal_entry_id": payment_journal_entry_id or invoice.get("payment_journal_entry_id"),
    **({"document_id": self_billing_document_id} if self_billing_document_id else {}),
    **({"document_id": copied_document_id} if copied_document_id else {}),
  }

  try:
    await event_bus.emit(event(SupplierInvoiceRegistered(supplier_invoice=registered, company_id=company, user_id=str(user_id))), session=session)
    if paid_privately:
      await event_bus.emit(
        event(SupplierInvoicePaid(supplier_invoice=registered, payment_amount=total, company_id=company, user_id=str(user_id))), session=session
      )
  except Exception as err:
    log.warning("supplier_invoice.registered event emission failed", error=str(err))

  if extraction_snapshot is not None:
    # The guards this registration ran: the underlag unbooked and its document free, the period open when a verifikat was
    # posted now, the payee compared with the supplier card, and the representation VAT cap.
    codes = [w["code"] for w in warnings]
    payee_code = next((code for code in codes if code in ("SUPPLIER_PAYEE_CHANGED", "SUPPLIER_PAYEE_NEW")), None)
    checks = [
      agent.passed("already_booked"),
      *([agent.passed("document_reuse")] if document_id else []),
      *([agent.passed("period_lock")] if books_on_registration or paid_privately else []),
      agent.warned("payee_alert", payee_code) if payee_code else agent.passed("payee_alert"),
      *([agent.warned("representation_vat_cap", "REPRESENTATION_VAT_CAP")] if "REPRESENTATION_VAT_CAP" in codes else []),
    ]
    await agent.record_inbox_decision(
      session,
      extraction_snapshot,
      {
        "supplier_invoice_id": invoice_id,
        "journal_entry_id": primary_journal_entry_id,
        "fields": {
          "supplier_name": supplier.get("name"),
          "supplier_org_number": supplier.get("org_number"),
          "invoice_number": body.get("supplier_invoice_number"),
          "invoice_date": invoice_date,
          "due_date": due_date,
          "payment_reference": body.get("payment_reference"),
          "currency": invoice.get("currency"),
          "total": total,
          "vat_amount": vat_amount,
          "accounts": agent.result_accounts([line["account_number"] for line in items]),
        },
        "lines": await agent.load_entry_lines(session, company_id, primary_journal_entry_id),
      },
      user_id,
      checks,
    )

  return CreateSupplierInvoiceResult(
    ok=True,
    invoice=registered,
    items=item_inserts,
    registration_journal_entry_id=registration_journal_entry_id,
    payment_journal_entry_id=payment_journal_entry_id,
    expense_claim=expense_claim,
    warnings=warnings,
  )


async def _privately_paid_claim_input(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  header: Mapping[str, Any],
  items: list[dict[str, Any]],
  supplier_type: str,
  entity_type: str,
  body: Mapping[str, Any],
  description: str,
  total: Any,
  vat_amount: Any,
  document_id: str | None,
  inbox_item_id: Any,
) -> dict[str, Any]:
  """What the utlägg writer gets for an invoice a person paid: the commit hands it to register_expense_claim and the dry
  run to plan_expense_claim, so the preview is the kontering the commit posts. `header` is the inserted row on the commit
  and the would-be row in a dry run."""
  payer: Literal["employee", "owner"] = "employee" if body.get("employee_id") else "owner"
  liability_account = resolve_expense_liability_account(entity_type, payer)  # type: ignore[arg-type]
  # A reverse-charge invoice paid by a person books the same fiktiv moms and basis pair as its registration verifikat
  # would (crm#1377): who paid does not change who reports the moms.
  options: dict[str, Any] = {"supplierType": supplier_type}
  if header.get("reverse_charge") is True:
    options["chartVatTreatments"] = await chart_vat_treatments.fetch_chart_vat_treatments(session, company_id)
  claim_input: dict[str, Any] = {
    "description": description,
    "expense_date": header["invoice_date"],
    "amount": total,
    "vat_amount": vat_amount,
    "currency": header["currency"],
    "expense_account": entries.largest_expense_account(items),
    "lines": entries.build_supplier_invoice_privately_paid_lines(header, items, liability_account, description, options),
  }
  if header.get("exchange_rate") is not None:
    claim_input["exchange_rate"] = header["exchange_rate"]
  if body.get("employee_id"):
    claim_input["employee_id"] = str(body["employee_id"])
  if payer == "owner":
    claim_input["claimant_name"] = (body.get("claimant_name") or "").strip() or owner_fallback_name(entity_type)
  if document_id:
    claim_input["document_id"] = document_id
  if inbox_item_id is not None:
    claim_input["inbox_item_id"] = inbox_item_id
  return claim_input


def _privately_paid_claim_failure(failure: claims_service.Failure, invoice_date: str) -> CreateSupplierInvoiceResult:
  """The claims writer's refusal as this service answers it, on the commit and in a dry run."""
  match failure.code:
    case "FISCAL_PERIOD_NOT_FOUND":
      return _fail("SI_CREATE_NO_FISCAL_PERIOD", {"invoice_date": invoice_date})
    case "EMPLOYEE_NOT_FOUND":
      return _fail("EMPLOYEE_NOT_FOUND")
    case "INBOX_ITEM_PAIR_BOOKED":
      # The pair guard in the claims writer: the other half of this purchase is booked already.
      return _fail("INBOX_ITEM_PAIR_ALREADY_BOOKED", {"reason": failure.detail or failure.code})
    case "INVALID_LINES":
      return _invalid("expense_claim_lines_invalid", detail=failure.detail)
    case _:
      return _fail("SI_CREATE_FAILED", {"reason": failure.code, "step": "expense_claim"})


async def preview_registration_verifikat(
  session: AsyncSession,
  company_id: UUID | str,
  log: Logger,
  *,
  header: Mapping[str, Any],
  items: list[dict[str, Any]],
  supplier_type: str,
  supplier_name: str | None,
  entity_type: str | None,
  body: Mapping[str, Any],
  books_on_registration: bool,
  paid_privately: bool,
  total: Any,
  vat_amount: Any,
  document_id: str | None,
  inbox_item_id: Any,
) -> dict[str, Any] | CreateSupplierInvoiceResult:
  """The verifikat a registration would post, without posting it (crm#1536), `{"verifikat"}`, or the commit's own
  refusal. Built by what the commit posts through: the utlägg plan when a person paid, else the registration builder when
  the invoice books now. Its accounts are then judged as the engine judges them: a BAS account merely absent from the
  chart passes, because the engine adds it; a deactivated account or a number outside BAS refuses with the
  AccountsNotInChartError the commit answers. `verifikat` is None when the registration posts none (kontantmetoden,
  defer_invoice_booking): the accounts are judged when the invoice is booked."""
  invoice_date = str(body["invoice_date"])
  try:
    async with session.begin_nested():
      if paid_privately and entity_type:
        claim_input = await _privately_paid_claim_input(
          session,
          company_id,
          header=header,
          items=items,
          supplier_type=supplier_type,
          entity_type=entity_type,
          body=body,
          description=build_supplier_description("Faktura", header["supplier_invoice_number"], supplier_name),
          total=total,
          vat_amount=vat_amount,
          document_id=document_id,
          inbox_item_id=inbox_item_id,
        )
        planned = await claims_service.plan_expense_claim(session, company_id, claim_input, dry_run=True)
        if isinstance(planned, claims_service.Failure):
          return _privately_paid_claim_failure(planned, invoice_date)
        entry_date, lines = str(claim_input["expense_date"]), planned.lines
      elif books_on_registration:
        entry_input = await entries.build_supplier_invoice_registration_entry_input(session, company_id, header, items, supplier_type, supplier_name)
        if entry_input is None:
          return _fail("SI_CREATE_NO_FISCAL_PERIOD", {"invoice_date": invoice_date})
        entry_date, lines = str(entry_input["entry_date"]), entry_input["lines"]
      else:
        return {"verifikat": None}
  except Exception as err:
    if is_bookkeeping_error(err):
      return _fail("SI_CREATE_FAILED", error=err)
    log.error("supplier invoice dry run could not build the verifikat", error=str(err))  # noqa: TRY400 -- the TS logged the error object
    step = "expense_claim" if paid_privately else "registration_journal_entry"
    return _fail("SI_CREATE_FAILED", {"reason": get_error_message(err), "step": step})

  unresolvable = await accounts.find_unresolvable_accounts(session, company_id, [line["account_number"] for line in lines])
  if unresolvable:
    return _fail("SI_CREATE_FAILED", error=AccountsNotInChartError(unresolvable))

  return {
    "verifikat": {
      "entry_date": entry_date,
      "lines": [
        {
          "account_number": line["account_number"],
          "debit_amount": line["debit_amount"],
          "credit_amount": line["credit_amount"],
          # The approver sees the tags the verifikat will carry.
          **({"dimensions": line["dimensions"]} if line.get("dimensions") else {}),
        }
        for line in lines
      ],
      "total_debit": sum_ore(line["debit_amount"] for line in lines),
      "total_credit": sum_ore(line["credit_amount"] for line in lines),
    }
  }


async def _duplicate_or_insert_failure(session: AsyncSession, company: str, log: Logger, body: dict[str, Any], error: Any) -> CreateSupplierInvoiceResult:
  """The insert failed. The unique index on (company_id, supplier_id, supplier_invoice_number) gets its own code with
  the invoice that holds the number: its credit note when it was credited, whether it is paid, and its verifikat."""
  code = sqlstate(error)
  message = db_message(error) if error is not None else ""
  # A self-billing invoice brings no number of its own: a clash on the series-assigned one is a failure.
  if not (code == "23505" and "idx_supplier_invoices_company_supplier_number" in (message or "")) or not body.get("supplier_invoice_number"):
    log.error("supplier invoice insert failed", error=message, pgCode=code)
    return _fail("SI_CREATE_FAILED", {"reason": get_error_message(error) or "unknown", "pg_code": code})

  return _fail(
    "SI_CREATE_DUPLICATE_INVOICE_NUMBER",
    {
      "supplier_id": str(body["supplier_id"]),
      "supplier_invoice_number": body["supplier_invoice_number"],
      "existing": await read_duplicate_number_holder(session, company, body["supplier_id"], body["supplier_invoice_number"]),
    },
  )


async def hard_delete_supplier_invoice(session: AsyncSession, company: str, invoice_id: str, log: Logger, reason: str) -> None:
  """Remove an invoice that never reached the books (no verifikat exists); its rows go with it (ON DELETE CASCADE)."""
  result = await attempt(
    session, "DELETE FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": invoice_id, "c": company}
  )
  if result.error is not None:
    log.error("supplier invoice rollback failed, orphan row", error=db_message(result.error), invoiceId=invoice_id, rollbackReason=reason)
  else:
    log.warning("supplier invoice rolled back (nothing was booked)", invoiceId=invoice_id, rollbackReason=reason)


async def _undo_failed_registration(
  session: AsyncSession, company: str, user_id: Any, log: Logger, invoice_id: str, registration_date: str, reason: str, known_entry_id: str | None = None
) -> None:
  """Undo a registration whose booking step failed: a posted registration entry is stornoed and the invoice kept as
  `reversed` (BFL 5 kap 5 §), otherwise nothing was booked and the row is removed. `registration_date`: the registration
  verifikat's own date, on which the storno is dated."""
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
    # While POSTING_EVENTS is on, the storno records ledger.storno of the invoice (system_derived: no one chose it).
    await posting_port.reverse_journal_entry(
      session,
      company,
      user_id,
      entry_id=entry_id,
      reversal_date=registration_date,
      event=lambda: supplier_invoice_storno_business_event(invoice_id, today_iso_stockholm(), link_basis_columns("system_derived")),
    )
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
