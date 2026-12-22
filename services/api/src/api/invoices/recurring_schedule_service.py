"""Recurring invoice schedule service (port of src/lib/invoices/recurring-schedule-service.ts, ported early by
invoicing.api.02).

  - execute_recurring_schedule: spawn one invoice from a schedule, optionally sending it. Used by the hourly
    invoices.recurring actor and by the "run now" route.
  - compute_next_run_date / roll_next_run_date_forward / compute_initial_run_date: the pure date helpers. Day-of-month
    values >28 are clamped to the last day of shorter months; the schedule keeps its day_of_month so it jumps back in
    months that have it. A stale date rolls forward in whole intervals, so a quarterly or yearly schedule keeps its
    month phase across an outage or a pause.

The TS took a `Date` and read its UTC calendar parts; the date helpers take that UTC calendar date. Amounts are the
TS's doubles, written as their Decimals.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.service import link_basis_columns
from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.currency import riksbanken
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, InvoiceSent, RecurringInvoiceExecuted, event
from api.integrations.payment_links import apply_payment_link_to_invoice
from api.invoices.email_recipients import (
  exceeds_invoice_email_recipient_limit,
  invoice_email_recipient_count,
  resolve_invoice_email_recipients,
  resolve_invoice_reply_to,
)
from api.invoices.insert_row import insert_returning, insert_rows
from api.invoices.invoice_deliveries import reserve_invoice_delivery, send_tracked_invoice_email
from api.invoices.issue_and_book import archive_issued_invoice_pdf, mark_invoice_sent_and_book, restore_unbooked_draft
from api.invoices.numbering import ensure_invoice_number
from api.invoices.payee import snapshot_invoice_payee
from api.invoices.payment_accounts import has_required_invoice_payment_account
from api.invoices.pdf_filename import invoice_pdf_filename
from api.invoices.recurring_placeholders import apply_recurring_placeholders, build_recurring_placeholder_values
from api.invoices.recurring_run_date import get_stockholm_date_hour, iso_from_parts, last_day_of_month
from api.invoices.recurring_schedule_items import is_text_line
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.invoices.rows import CUSTOMER_JSON, ITEMS_JSON, select_one
from api.invoices.seller_vat_number import has_required_seller_vat_number
from api.invoices.vat_rules import get_permitted_vat_rates, get_vat_rules
from api.mailer import service as mailer_service
from api.mailer.invoice_sender import resolve_invoice_sender
from api.mailer.invoice_templates import InvoiceEmailData, generate_invoice_email_html, generate_invoice_email_subject, generate_invoice_email_text
from api.money import js_round2, to_double
from api.onboarding import service as onboarding_service

__all__ = [
  "ExecuteResult",
  "compute_initial_run_date",
  "compute_next_run_date",
  "execute_recurring_schedule",
  "get_stockholm_date_hour",
  "roll_next_run_date_forward",
]

_log = structlog.get_logger("invoices/recurring-schedule-service")
_ANCHOR = js_re(r"^(\d{4})-(\d{2})-(\d{2})$")

# The schedule warning when auto-send stopped before anything was issued.
MANUAL_SEND_WARNING = "Auto-utskick misslyckades: fakturan finns som utkast och kan skickas manuellt."


def _assert_valid_cadence(day_of_month: int, interval_months: int) -> None:
  if not isinstance(day_of_month, int) or day_of_month < 1 or day_of_month > 31:
    raise ValueError(f"invalid day_of_month: {day_of_month}")
  if not isinstance(interval_months, int) or interval_months < 1 or interval_months > 12:
    raise ValueError(f"invalid interval_months: {interval_months}")


def compute_next_run_date(reference: date, day_of_month: int, interval_months: int = 1) -> str:
  """The occurrence one interval after the reference's month, day_of_month clamped to that month's length."""
  _assert_valid_cadence(day_of_month, interval_months)
  next_m = reference.month - 1 + interval_months
  next_year = reference.year + next_m // 12
  next_month = next_m % 12
  return iso_from_parts(next_year, next_month, min(day_of_month, last_day_of_month(next_year, next_month)))


def roll_next_run_date_forward(anchor_date: str, today: date, day_of_month: int, interval_months: int = 1, *, allow_today: bool = False) -> str:
  """Roll a missed (or being-edited) next_run_date forward on the schedule's own month grid until it is on-or-after
  today (allow_today, the cron's stale roll-forward) or strictly after today (edits and reactivation). Anchoring on
  the stale date keeps a quarterly schedule on its Jan/Apr/Jul/Oct phase."""
  _assert_valid_cadence(day_of_month, interval_months)
  match = _ANCHOR.search(anchor_date)
  if match is None:
    raise ValueError(f"invalid anchor date: {anchor_date}")
  year = int(match.group(1))
  month0 = int(match.group(2)) - 1
  anchor_day = int(match.group(3))
  if month0 < 0 or month0 > 11 or anchor_day < 1 or anchor_day > last_day_of_month(year, month0):
    raise ValueError(f"invalid anchor date: {anchor_date}")
  today_iso = iso_from_parts(today.year, today.month - 1, today.day)
  candidate = iso_from_parts(year, month0, min(day_of_month, last_day_of_month(year, month0)))
  while candidate < today_iso if allow_today else candidate <= today_iso:
    m = month0 + interval_months
    year += m // 12
    month0 = m % 12
    candidate = iso_from_parts(year, month0, min(day_of_month, last_day_of_month(year, month0)))
  return candidate


def _sort_order(item: Mapping[str, Any]) -> Any:
  return item.get("sort_order") or 0


@dataclass(slots=True)
class ExecuteResult:
  invoice_id: str
  invoice_number: str | None
  auto_sent: bool
  warning: str | None


@dataclass(slots=True)
class _AutoSendOutcome:
  """How one auto-send ended: `sent` means the email reached the provider; `warning` is what the schedule shows."""

  sent: bool
  warning: str | None = None


class _PaymentLinkLog:
  """The MinimalLog the payment-link helper writes its non-blocking warnings to."""

  def warn(self, message: str, *args: Any) -> None:
    _log.warning(message, context=args[0] if args else None)


async def _maybe_row(session: AsyncSession, sql: str, values: dict[str, Any]) -> dict[str, Any] | None:
  try:
    async with session.begin_nested():
      return await select_one(session, sql, values)
  except DBAPIError:
    return None


async def execute_recurring_schedule(
  session: AsyncSession, schedule: dict[str, Any], today: datetime | None = None, *, suppress_auto_send: bool = False
) -> ExecuteResult:
  """Spawn one invoice from a schedule. Always creates the invoice; auto_send additionally renders, issues (status
  sent + verifikat, fail closed), then emails and archives the PDF. A refused verifikat stops the send and comes back
  as the schedule's warning. `suppress_auto_send` is the route-level sandbox suppression (ASVS V2.3): the invoice is
  still created as a numbered draft.

  Idempotency: the caller checks last_run_at before calling, to prevent a double spawn on cron retries."""
  now = today or datetime.now(UTC)
  company_id = str(schedule["company_id"])
  op_log = _log.bind(scheduleId=str(schedule["id"]), companyId=company_id)

  # 1. The customer resolves the VAT rules.
  customer = await _maybe_row(
    session,
    "SELECT * FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(schedule["customer_id"]), "c": company_id},
  )
  if customer is None:
    raise RuntimeError(f"customer not found for schedule {schedule['id']}")

  vat_rules = get_vat_rules(customer["customer_type"], customer.get("vat_number_validated"), customer.get("country"))
  # Gate on the PERMITTED set, not the picker default, exactly like build_invoice_write_data.
  allowed_rates = {r.rate for r in get_permitted_vat_rates(customer["customer_type"], customer.get("vat_number_validated"), customer.get("country"))}

  # 2. Amounts (mirrors POST /invoices). Text rows carry no amounts and never book.
  all_items = sorted((dict(item) for item in schedule.get("items") or []), key=_sort_order)
  items = [item for item in all_items if not is_text_line(item)]
  if not items:
    raise RuntimeError(f"schedule {schedule['id']} has no billable items")

  # VAT registration gate (issue #1719): a non-momsregistrerad company books no output VAT, so every line is zeroed.
  vat_settings = await _maybe_row(session, "SELECT vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
  not_vat_registered = (vat_settings or {}).get("vat_registered") is False
  if not_vat_registered:
    for item in items:
      item["vat_rate"] = 0

  def rate_of(item: Mapping[str, Any]) -> Any:
    return item["vat_rate"] if item.get("vat_rate") is not None else vat_rules.rate

  subtotal = 0.0
  for item in items:
    subtotal += to_double(item["quantity"]) * to_double(item["unit_price"])
  vat_amount = 0.0
  for item in items:
    item_rate = rate_of(item)
    if item_rate not in allowed_rates:
      raise RuntimeError(f"VAT rate {js_number(to_double(item_rate))}% not allowed for customer type {customer['customer_type']}")
    line_total = to_double(item["quantity"]) * to_double(item["unit_price"])
    vat_amount += to_double(js_round2(line_total * to_double(item_rate) / 100))
  total = subtotal + vat_amount

  unique_rates = list(dict.fromkeys(rate_of(item) for item in items))
  is_mixed_rate = len(unique_rates) > 1

  # 3. Dates: invoice_date = today (UTC), due_date = + payment_terms_days.
  invoice_day = now.astimezone(UTC).date()
  invoice_date = invoice_day.isoformat()
  due_date = (invoice_day + timedelta(days=int(schedule["payment_terms_days"]))).isoformat()

  # Placeholders resolve against the invoice date and the schedule's current period, in the customer's language.
  placeholder_values = build_recurring_placeholder_values(
    run_date=invoice_date,
    period_start=schedule.get("period_start"),
    interval_months=schedule.get("interval_months") or 1,
    lang="en" if customer.get("language") == "en" else "sv",
  )

  # 4. Foreign currency: the rate on the invoice date, through the exchange_rates cache. A missing rate only skips
  #    the SEK columns: the cron deliberately does not fail closed here.
  exchange_rate: Any = None
  exchange_rate_date: str | None = None
  subtotal_sek: Any = None
  vat_amount_sek: Any = None
  total_sek: Any = None
  if schedule["currency"] != "SEK":
    rate_data = await riksbanken.fetch_exchange_rate(schedule["currency"], invoice_date, session)
    if rate_data:
      exchange_rate = rate_data["rate"]
      exchange_rate_date = rate_data["date"]
      subtotal_sek = riksbanken.convert_to_sek(subtotal, exchange_rate)
      vat_amount_sek = riksbanken.convert_to_sek(vat_amount, exchange_rate)
      total_sek = riksbanken.convert_to_sek(total, exchange_rate)

  # 5. The invoice header.
  try:
    async with session.begin_nested():
      invoice = await insert_returning(
        session,
        "invoices",
        {
          "user_id": schedule["user_id"],
          "company_id": company_id,
          "customer_id": schedule["customer_id"],
          "invoice_number": None,
          "invoice_date": invoice_date,
          "due_date": due_date,
          "delivery_date": None,
          "currency": schedule["currency"],
          "exchange_rate": exchange_rate,
          "exchange_rate_date": exchange_rate_date,
          "subtotal": subtotal,
          "subtotal_sek": subtotal_sek,
          "vat_amount": vat_amount,
          "vat_amount_sek": vat_amount_sek,
          "total": total,
          "total_sek": total_sek,
          "remaining_amount": total,
          "vat_treatment": "exempt" if not_vat_registered else vat_rules.treatment,
          "vat_rate": None if is_mixed_rate else (unique_rates[0] if unique_rates else vat_rules.rate),
          "moms_ruta": None if not_vat_registered else vat_rules.moms_ruta,
          "reverse_charge_text": None if not_vat_registered else (vat_rules.reverse_charge_text or None),
          "your_reference": schedule.get("your_reference"),
          "our_reference": schedule.get("our_reference"),
          "notes": apply_recurring_placeholders(schedule.get("notes"), placeholder_values),
          # Carried verbatim so cron-spawned invoices book with the schedule's dimension tags.
          "default_dimensions": schedule.get("default_dimensions") or {},
          "document_type": "invoice",
        },
      )
  except DBAPIError as e:
    raise RuntimeError(f"failed to insert invoice from schedule: {pg_error_message(e) or 'unknown'}") from e
  invoice_id = str(invoice["id"])

  # 6. The items. Text rows keep the manual text-row shape (description only, every amount zero, never booked).
  item_rows: list[dict[str, Any]] = []
  for index, item in enumerate(all_items):
    description = apply_recurring_placeholders(item.get("description"), placeholder_values)
    if is_text_line(item):
      item_rows.append(
        {
          "invoice_id": invoice_id,
          "sort_order": index,
          "line_type": "text",
          "description": description,
          "quantity": 0,
          "unit": "",
          "unit_price": 0,
          "line_total": 0,
          "vat_rate": 0,
          "vat_amount": 0,
          "dimensions": {},
        }
      )
      continue
    item_rate = rate_of(item)
    line_total = to_double(item["quantity"]) * to_double(item["unit_price"])
    item_rows.append(
      {
        "invoice_id": invoice_id,
        "sort_order": index,
        "line_type": "product",
        "description": description,
        "quantity": item["quantity"],
        "unit": item["unit"],
        "unit_price": item["unit_price"],
        "line_total": line_total,
        "vat_rate": item_rate,
        "vat_amount": js_round2(line_total * to_double(item_rate) / 100),
        "dimensions": item.get("dimensions") or {},
      }
    )
  try:
    async with session.begin_nested():
      await insert_rows(session, "invoice_items", item_rows)
  except DBAPIError as e:
    # Hard delete is safe only because no number has been assigned yet (step 7 assigns it).
    try:
      async with session.begin_nested():
        await session.execute(text("DELETE FROM invoices WHERE id = CAST(:id AS uuid)"), {"id": invoice_id})
    except DBAPIError:
      pass
    raise RuntimeError(f"failed to insert invoice items: {pg_error_message(e)}") from e

  # 7. The F-series number.
  try:
    await ensure_invoice_number(session, company_id, invoice)
  except Exception as err:
    # Soft-cancel to preserve the F-series sequence (ML 17 kap 24§).
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE invoices SET status = 'cancelled' WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft'"),
          {"id": invoice_id, "c": company_id},
        )
    except DBAPIError:
      pass
    raise RuntimeError(f"failed to assign invoice number: {err}") from err

  # 8. Re-fetch with relations so the PDF, email and events have full data.
  complete_invoice = await _maybe_row(
    session, f"SELECT i.*, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items FROM invoices i WHERE i.id = CAST(:id AS uuid)", {"id": invoice_id}
  )
  if complete_invoice is None:
    raise RuntimeError("failed to reload created invoice")

  user_id = str(schedule["user_id"])
  await event_bus.emit(event(InvoiceCreated(invoice=complete_invoice, company_id=company_id, user_id=user_id)), session=session)

  auto_sent = False
  warning: str | None = None

  # 9. Auto-send. A failure below keeps the invoice (a numbered draft, or issued and booked when only the email
  #    failed) and surfaces a Swedish warning on the schedule.
  if schedule.get("auto_send") and suppress_auto_send:
    op_log.warning("auto-send suppressed by route-level sandbox guard", invoiceId=invoice_id)
    warning = MANUAL_SEND_WARNING
  elif schedule.get("auto_send"):
    try:
      outcome = await _send_invoice_from_schedule(session, company_id, user_id, complete_invoice)
      auto_sent = outcome.sent
      warning = outcome.warning if outcome.warning is not None else (None if outcome.sent else MANUAL_SEND_WARNING)
    except Exception as err:
      op_log.error("auto-send failed for recurring schedule", error=repr(err), invoiceId=invoice_id)
      warning = f"Auto-utskick misslyckades: {err}"

  await event_bus.emit(
    event(
      RecurringInvoiceExecuted(
        schedule_id=str(schedule["id"]), invoice=complete_invoice, auto_sent=auto_sent, warning=warning, company_id=company_id, user_id=user_id
      )
    ),
    session=session,
  )

  return ExecuteResult(invoice_id=invoice_id, invoice_number=complete_invoice.get("invoice_number"), auto_sent=auto_sent, warning=warning)


async def _send_invoice_from_schedule(session: AsyncSession, company_id: str, user_id: str, invoice: dict[str, Any]) -> _AutoSendOutcome:
  """Render the PDF, issue the invoice (status sent + verifikat, fail closed), then email it. Mirrors the send route
  inline, without its auth chain. An email that fails after a verifikat was posted leaves the invoice issued and
  booked (a posted verifikat is never undone); with nothing booked the draft is put back."""
  invoice_id = str(invoice["id"])
  customer = invoice.get("customer") or {}
  email_service = mailer_service.get_email_service()
  if not email_service.is_configured():
    _log.warning("email service not configured; recurring schedule cannot auto-send", invoiceId=invoice_id)
    return _AutoSendOutcome(sent=False)
  # The sandbox must never deliver a real email: the cron and run-now reach this without a route-level guard.
  if await onboarding_service.is_sandbox_company(session, company_id):
    _log.warning("sandbox company; recurring schedule cannot auto-send", invoiceId=invoice_id, companyId=company_id)
    return _AutoSendOutcome(sent=False)
  # Paywall: email sending is a paid capability; the invoice is still created (freeze-and-retain).
  if not await capabilities.has_capability(session, company_id, CAPABILITY.email_send):
    _log.warning("company lacks email_send capability; recurring schedule cannot auto-send", invoiceId=invoice_id, companyId=company_id)
    return _AutoSendOutcome(sent=False)
  if not js_trim(customer.get("email") or ""):
    _log.warning("customer has no email; recurring schedule cannot auto-send", invoiceId=invoice_id, customerId=str(customer.get("id")))
    return _AutoSendOutcome(sent=False)

  company = await _maybe_row(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
  if company is None:
    raise RuntimeError("company settings missing: cannot send invoice")
  payee_snapshot = await snapshot_invoice_payee(session, company_id, invoice)
  if not payee_snapshot.ok:
    _log.warning("chosen payee account is no longer usable; recurring schedule cannot auto-send", invoiceId=invoice_id, **(payee_snapshot.details or {}))
    return _AutoSendOutcome(sent=False)
  invoice["payment_details"] = payee_snapshot.payee
  if not has_required_invoice_payment_account(company, invoice):
    _log.warning("invoice currency has no usable payment account; recurring schedule cannot auto-send", invoiceId=invoice_id, currency=invoice.get("currency"))
    return _AutoSendOutcome(sent=False)
  if not has_required_seller_vat_number(company, invoice):
    _log.warning("registered company has no VAT number; recurring schedule cannot auto-send", invoiceId=invoice_id)
    return _AutoSendOutcome(sent=False)
  recipients = resolve_invoice_email_recipients(
    to=customer["email"],
    configured_cc=company.get("invoice_email_cc_addresses"),
    configured_bcc=company.get("invoice_email_bcc_addresses"),
    customer_cc=customer.get("invoice_email_cc_addresses"),
    customer_bcc=customer.get("invoice_email_bcc_addresses"),
  )
  if exceeds_invoice_email_recipient_limit(recipients):
    _log.warning(
      "invoice has too many email recipients; recurring schedule cannot auto-send",
      invoiceId=invoice_id,
      recipientCount=invoice_email_recipient_count(recipients),
    )
    return _AutoSendOutcome(sent=False)
  try:
    delivery_id = await reserve_invoice_delivery(session, company_id=company_id, user_id=user_id, invoice_id=invoice_id)
  except Exception as err:
    _log.error("failed to reserve recurring invoice delivery", error=repr(err), invoiceId=invoice_id, companyId=company_id)
    return _AutoSendOutcome(sent=False)

  items = sorted(invoice.get("items") or [], key=_sort_order)

  # An online payment link (extension-provided) so the email button and PDF QR carry it. Best-effort.
  link = await apply_payment_link_to_invoice(session, company_id, user_id, invoice, _PaymentLinkLog())
  if link.get("failure"):
    _log.warning("payment link creation failed for recurring invoice; sending without it", invoiceId=invoice_id, reason=link["failure"])

  # Rendered as 'sent' so the customer doesn't receive a "UTKAST" stamp. A recurring run only produces real invoices.
  renderable_invoice = {**invoice, "status": "sent"}
  rendered = await render_invoice_pdf_buffer(invoice=renderable_invoice, customer=customer, items=items, company=company, payment_account_required=True)

  # Issue before the email leaves: status sent + the verifikat, fail closed.
  issue_log = _log.bind(invoiceId=invoice_id)
  issued = await mark_invoice_sent_and_book(session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, log=issue_log)
  label = invoice.get("invoice_number") or ""
  if not issued.ok:
    if issued.error_code == "INVOICE_MARK_SENT_BOOK_FAILED":
      _log.warning("recurring invoice not sent: its verifikat was refused", invoiceId=invoice_id, reason=issued.reason)
      reason = f" {issued.reason}" if issued.reason else ""
      return _AutoSendOutcome(
        sent=False,
        warning=(
          f"Auto-utskick stoppades: faktura {label} kunde inte bokföras och har inte skickats till kunden.{reason} Fakturan ligger kvar som utkast: "
          + "åtgärda orsaken (i schemat om den kommer därifrån) och skicka fakturan manuellt."
        ),
      )
    _log.warning("recurring invoice not sent: the status could not be set to sent", invoiceId=invoice_id, errorCode=issued.error_code)
    return _AutoSendOutcome(sent=False)
  journal_entry_id = issued.journal_entry_id
  follow_up_warnings = [failure.reason for failure in issued.partial_failures]

  # Cron send: no user to fall back to for Reply-To.
  reply_to = resolve_invoice_reply_to(company)
  email_data = InvoiceEmailData(invoice=renderable_invoice, customer=customer, company=company, reply_to=reply_to)
  filename = invoice_pdf_filename(
    company_name=company.get("company_name"),
    customer_name=customer.get("name"),
    invoice_number=invoice.get("invoice_number"),
    invoice_id=invoice_id,
    invoice_date=invoice.get("invoice_date"),
    document_type=invoice.get("document_type"),
  )
  result = None
  try:
    result = await send_tracked_invoice_email(
      session,
      email_service=email_service,
      company_id=company_id,
      user_id=user_id,
      invoice_id=invoice_id,
      delivery_id=delivery_id,
      to=recipients["to"],
      cc=recipients["cc"],
      bcc=recipients["bcc"],
      subject=generate_invoice_email_subject(email_data),
      html=generate_invoice_email_html(email_data),
      text_body=generate_invoice_email_text(email_data),
      reply_to=reply_to,
      from_name=company.get("company_name") or None,
      from_=await resolve_invoice_sender(session, company_id, company.get("company_name")),
      filename=filename,
      pdf_buffer=rendered.buffer,
    )
  except Exception as err:
    _log.error("failed to persist recurring invoice delivery before send", error=repr(err), invoiceId=invoice_id)

  if result is not None and result.tracking_warning:
    _log.error(
      "recurring invoice delivery snapshot requires reconciliation", error=result.tracking_warning, invoiceId=invoice_id, deliveryId=result.delivery_id
    )

  if result is None or not result.success:
    if result is not None:
      _log.error("email provider failed in recurring schedule auto-send", error=result.error or "unknown", invoiceId=invoice_id)
    # Nothing booked: nothing irreversible happened, so the draft is put back.
    if not journal_entry_id and await restore_unbooked_draft(session, company_id, invoice_id, issue_log):
      return _AutoSendOutcome(sent=False)
    # Issued and booked but not delivered: finish it the way mark-sent does, underlag archived on the verifikat.
    archive_failure = await archive_issued_invoice_pdf(
      session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, journal_entry_id=journal_entry_id, log=issue_log
    )
    if archive_failure is not None:
      follow_up_warnings.append(archive_failure.reason)
    await event_bus.emit(event(InvoiceSent(invoice={**invoice, "status": "sent"}, company_id=company_id, user_id=user_id)), session=session)
    booked = " och bokförd" if journal_entry_id else ""
    return _AutoSendOutcome(
      sent=False,
      warning=" ".join(
        [f"Faktura {label} är utfärdad{booked} men e-postmeddelandet kunde inte skickas. Ladda ned fakturan och skicka den till kunden.", *follow_up_warnings]
      ),
    )

  if journal_entry_id:
    try:
      await document_service.link_to_journal_entry(session, company_id, result.document_id, journal_entry_id, link_basis_columns("system_derived"))
    except Exception as err:
      _log.error("failed to link recurring invoice PDF to journal entry", error=repr(err), invoiceId=invoice_id, documentId=result.document_id)
      follow_up_warnings.append("Fakturans arkiverade PDF kunde inte kopplas till verifikationen.")

  await event_bus.emit(event(InvoiceSent(invoice={**invoice, "status": "sent"}, company_id=company_id, user_id=user_id)), session=session)

  if follow_up_warnings:
    return _AutoSendOutcome(sent=True, warning=f"Fakturan skickades, men: {' '.join(follow_up_warnings)}")
  return _AutoSendOutcome(sent=True)


def compute_initial_run_date(today: date, day_of_month: int, start_date: str | None = None) -> str:
  """The first next_run_date: start_date when given; else this month's occurrence when today is on or before it,
  next month's otherwise."""
  if start_date:
    return start_date
  if day_of_month < 1 or day_of_month > 31:
    raise ValueError(f"invalid day_of_month: {day_of_month}")
  this_month_day = min(day_of_month, last_day_of_month(today.year, today.month - 1))
  if today.day <= this_month_day:
    return iso_from_parts(today.year, today.month - 1, this_month_day)
  return compute_next_run_date(today, day_of_month)
