"""Recurring invoice schedule service (port of src/lib/invoices/recurring-schedule-service.ts, ported early by
invoicing.api.02, at head by invoicing.delta.04).

  - execute_recurring_schedule: spawn one invoice from a schedule, optionally sending it. Used by one run
    (api.invoices.recurring_schedule_run), the hourly invoices.recurring actor's and the "run now" route's.
  - compute_next_run_date / roll_next_run_date_forward / compute_initial_run_date: the pure date helpers. Day-of-month
    values >28 are clamped to the last day of shorter months; the schedule keeps its day_of_month so it jumps back in
    months that have it. A stale date rolls forward in whole intervals, so a quarterly or yearly schedule keeps its
    month phase across an outage or a pause.

The TS took a `Date` and read its UTC calendar parts; compute_next_run_date and roll_next_run_date_forward take that UTC
calendar date. Amounts are the TS's doubles, written as their Decimals.

For a caller that records the invoice (`on_invoice_created`), the session is the run's own and each write the TS sent as
a request of its own commits here (_step, _land): the invoice must be durable before the schedule names it, and issued
and booked before its email leaves. Without the hook everything stays in the caller's transaction.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import uuid4

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.bookkeeping.rows import pg_error_code
from api.bookkeeping.service import link_basis_columns
from api.common.dates import invoice_due_date, today_iso_stockholm
from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.customers.invoice_defaults import customer_invoice_marking, your_reference_for_new_invoice
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, RecurringInvoiceExecuted, event
from api.integrations.payment_links import apply_payment_link_to_invoice
from api.invoices.build_invoice_write import is_balance_sheet_account
from api.invoices.consumer_credit import consumer_credit_applies, consumer_invoice_terms, is_invoice_fee_line
from api.invoices.email_recipients import (
  exceeds_invoice_email_recipient_limit,
  invoice_email_recipient_count,
  resolve_invoice_email_recipients,
  resolve_invoice_reply_to,
)
from api.invoices.insert_row import insert_returning, insert_rows
from api.invoices.invoice_deliveries import reserve_invoice_delivery, send_tracked_invoice_email
from api.invoices.invoice_sent_event import emit_invoice_sent
from api.invoices.issue_and_book import archive_issued_invoice_pdf, issuable, mark_invoice_sent_and_book, restore_unbooked_draft
from api.invoices.line_amounts import compute_line_net, compute_line_vat
from api.invoices.numbering import InvoiceNumberSeriesBehindError, ensure_invoice_number
from api.invoices.payee import snapshot_invoice_payee
from api.invoices.pdf_filename import invoice_pdf_filename
from api.invoices.recurring_placeholders import apply_recurring_placeholders, build_recurring_placeholder_values
from api.invoices.recurring_run_date import first_run_date_on_or_after, get_stockholm_date_hour, iso_from_parts, last_day_of_month
from api.invoices.recurring_schedule_claim import error_text
from api.invoices.recurring_schedule_items import is_text_line
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.invoices.rows import CUSTOMER_JSON, ITEMS_JSON, select_one
from api.invoices.vat_rules import get_article_vat_rate_adoption_set, get_permitted_vat_rates, get_vat_rules
from api.mailer import service as mailer_service
from api.mailer.invoice_sender import resolve_invoice_sender
from api.mailer.invoice_templates import InvoiceEmailData, generate_invoice_email_html, generate_invoice_email_subject, generate_invoice_email_text
from api.money import round_ore_double, to_double
from api.onboarding import service as onboarding_service

__all__ = [
  "ExecuteResult",
  "RecurringInvoiceKeptError",
  "RecurringRecordNotLandedError",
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


def compute_initial_run_date(now: datetime, day_of_month: int, start_date: str | None = None) -> str:
  """The first next_run_date: start_date when given, otherwise the first occurrence of day_of_month on or after today.
  "Today" is Stockholm's calendar day for the instant `now`, the day the start_date validation uses."""
  if start_date:
    return start_date
  return first_run_date_on_or_after(get_stockholm_date_hour(now)[0], day_of_month)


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


# Called once the invoice exists (header and lines), before the auto-send: the caller records the invoice on the schedule
# here. The send is the slow part of a run, so a run killed during it would otherwise leave a schedule that knows nothing
# of its invoice, and the next run would bill the same period again.
#
# An error does not prove the record failed. So the draft is removed only when the hook raises
# RecurringRecordNotLandedError, the caller's word that its record did not land and now never will; the hook's error is
# re-raised only once the removal is confirmed, and the caller may then give the run back. Any other error, or a removal
# that is not confirmed, keeps the draft and is raised as RecurringInvoiceKeptError. After the record, a failure is raised
# as RecurringInvoiceKeptError as well: the invoice is in place and the caller must not retry the run.
type OnInvoiceCreated = Callable[[str], Awaitable[None]]


class RecurringRecordNotLandedError(Exception):
  """Raised by an on_invoice_created hook whose record certainly did not land and can no longer land: the run's draft is
  removed, and nothing points at it. `held_at` is the hold the hook left on the schedule (hold_recurring_schedule_run),
  which the caller gives back once the removal is confirmed."""

  def __init__(self, invoice_id: str, reason: str, held_at: datetime | None = None) -> None:
    super().__init__(reason)
    self.invoice_id = invoice_id
    self.held_at = held_at


class RecurringInvoiceKeptError(Exception):
  """The run failed with its invoice still in place, or possibly in place (a header INSERT that answered an error may have
  landed); only raised for a caller that records through on_invoice_created. The caller keeps its claim, so no second
  invoice is created for the run, and tells the user to look at the invoice."""

  def __init__(self, invoice_id: str, reason: BaseException) -> None:
    super().__init__(error_text(reason))
    self.invoice_id = invoice_id
    self.reason = reason


def _kept_or_plain(durable: bool, invoice_id: str, failure: Exception) -> Exception:
  """A failure that may leave a draft behind: for a caller that records, kept; for any other caller, as it is."""
  return RecurringInvoiceKeptError(invoice_id, failure) if durable else failure


# The SQLSTATE classes a statement raises itself, before any commit: data, integrity, access, raise. The rest, by code:
# transaction rollbacks (not 40003, statement completion unknown).
_REFUSED_SQLSTATE_CLASSES = frozenset({"22", "23", "42", "P0"})
_REFUSED_CODES = frozenset({"40001", "40002", "40P01"})


def _write_refused(error: BaseException) -> bool:
  """Whether a failed write, for a row known to be absent, proves that it did not land and never will: the database
  refused it and its transaction rolled back, or it was never sent (no connection, no pool connection in time: PostgREST's
  PGRST000-003). Only ever asked once the row is read back absent. Any other failure (a reset connection, a timeout) may
  hide a write that landed."""
  if isinstance(error, (PoolTimeoutError, ConnectionRefusedError)):
    return True
  code = (pg_error_code(error) if isinstance(error, DBAPIError) else None) or ""
  return code in _REFUSED_CODES or (len(code) == 5 and code[:2] in _REFUSED_SQLSTATE_CLASSES)


async def _land(session: AsyncSession, durable: bool) -> None:
  """Commit what a recording run has written so far; nothing for a caller without the hook."""
  if not durable:
    return
  try:
    await session.commit()
  except Exception:
    await session.rollback()
    raise


@asynccontextmanager
async def _step(session: AsyncSession, durable: bool) -> AsyncIterator[None]:
  """One request of the TS: a savepoint in the caller's transaction, or a transaction of its own for a recording run."""
  try:
    async with session.begin_nested():
      yield
    await _land(session, durable)
  except Exception:
    if durable:
      await session.rollback()
    raise


async def _insert_header(session: AsyncSession, durable: bool, values: dict[str, Any]) -> None:
  async with _step(session, durable):
    await insert_returning(session, "invoices", values)


async def _read_back_header(session: AsyncSession, invoice_id: str, company_id: str) -> bool:
  """Whether the header is there: asked after an INSERT that answered an error. A failed read propagates."""
  async with session.begin_nested():
    row = await session.execute(
      text("SELECT id FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": invoice_id, "c": company_id}
    )
    return row.first() is not None


async def _insert_lines(session: AsyncSession, durable: bool, rows: list[dict[str, Any]]) -> None:
  async with _step(session, durable):
    await insert_rows(session, "invoice_items", rows)


async def _delete_unnumbered_draft(session: AsyncSession, durable: bool, invoice_id: str) -> bool:
  async with _step(session, durable):
    rows = await session.execute(
      text("DELETE FROM invoices WHERE id = CAST(:id AS uuid) AND invoice_number IS NULL AND status = 'draft' RETURNING id"), {"id": invoice_id}
    )
    return rows.first() is not None


async def _remove_unnumbered_draft(session: AsyncSession, durable: bool, op_log: Any, invoice_id: str, why: str) -> bool:
  """Remove a draft this run created and cannot use. The filter is the guard: an invoice that has a number or has left
  draft is never deleted from here. Its lines go with it and no F-series number was taken. Answers whether the draft is
  confirmed gone; one that is not is logged as an error."""
  error: str | None = None
  removed = False
  try:
    removed = await _delete_unnumbered_draft(session, durable, invoice_id)
  except Exception as e:
    error = error_text(e)
  if not removed:
    op_log.error(
      "recurring draft could not be removed; a retry of the run creates a second draft beside it",
      error=error or "no unnumbered draft matched the delete",
      invoiceId=invoice_id,
      why=why,
    )
  return removed


async def _load_schedule_articles(session: AsyncSession, company_id: str, items: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
  """This company's articles linked from the schedule's product lines, by id."""
  ids = list(dict.fromkeys(str(item["article_id"]) for item in items if not is_text_line(item) and item.get("article_id")))
  if not ids:
    return {}
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(
            "SELECT id, article_number, revenue_account, vat_rate FROM articles"
            + " WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))"
          ),
          {"c": company_id, "ids": ids},
        )
      ).mappings()
      return {str(row["id"]): dict(row) for row in rows}
  except DBAPIError as e:
    # A failed read must not quietly book linked lines by VAT treatment.
    raise RuntimeError(f"article read failed: {error_text(e)}") from e


async def _load_active_posting_accounts(session: AsyncSession, company_id: str, accounts: Sequence[str]) -> set[str]:
  """The given accounts that are active class 1-3 accounts in the company's chart."""
  unique = list(dict.fromkeys(accounts))
  if not unique:
    return set()
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("""
          SELECT account_number FROM chart_of_accounts
          WHERE company_id = CAST(:c AS uuid) AND account_class BETWEEN 1 AND 3 AND is_active AND account_number = ANY(CAST(:accounts AS text[]))
        """),
        {"c": company_id, "accounts": unique},
      )
      return {row.account_number for row in rows}
  except DBAPIError as e:
    raise RuntimeError(f"chart of accounts read failed: {error_text(e)}") from e


async def _company_vat_registered(session: AsyncSession, company_id: str) -> bool | None:
  try:
    async with session.begin_nested():
      row = await select_one(session, "SELECT vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
  except DBAPIError as e:
    # A failed read must not read as "registered": the invoice would carry VAT the company may not charge, and with
    # auto_send it is issued and mailed.
    raise RuntimeError(f"VAT registration read failed: {error_text(e)}") from e
  return (row or {}).get("vat_registered")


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
  session: AsyncSession,
  schedule: dict[str, Any],
  today: datetime | None = None,
  *,
  suppress_auto_send: bool = False,
  on_invoice_created: OnInvoiceCreated | None = None,
) -> ExecuteResult:
  """Spawn one invoice from a schedule. Always creates it as an unnumbered draft, like "Spara som utkast": the F-series
  number is taken when the draft is issued, so a draft removed before that leaves no gap (ML 17 kap 24 § p. 2, crm#1285).
  auto_send additionally numbers, renders, issues (status sent + verifikat, fail closed), then emails and archives the
  PDF. A refused verifikat stops the send and comes back as the schedule's warning. `suppress_auto_send` is the
  route-level sandbox suppression (ASVS V2.3): the invoice is still created as an unnumbered draft.

  `on_invoice_created` marks a recording caller, whose own session this must then be (it is committed step by step).

  Idempotency: the caller checks last_run_at before calling, to prevent a double spawn on cron retries."""
  now = today or datetime.now(UTC)
  durable = on_invoice_created is not None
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
  # A stored rate that is not a Swedish rate this customer may lawfully carry refuses the run.
  allowed_rates = {r.rate for r in get_permitted_vat_rates(customer["customer_type"], customer.get("vat_number_validated"), customer.get("country"))}
  # The line's rate follows the customer's VAT treatment, by the invoice editor's rule: a stored rate is adopted only when
  # it is in the customer's DEFAULT set, otherwise the customer's default applies. The schedule dialog never asked for a
  # rate (it stored 25 on every line), so a stored rate is a prefill, not a choice: under huvudregeln (ML 6 kap 33 §) a
  # service to a foreign business is taxed where the buyer is established (crm#1285).
  adoptable_rates = get_article_vat_rate_adoption_set(customer["customer_type"], customer.get("vat_number_validated"), customer.get("country"))
  # A line picked from the artikelregister (accounted#52) becomes an invoice line with that article: its number and
  # revenue account are copied, and a line without a rate of its own takes the article's under the same adoption rule. The
  # read is company-scoped, so a link to another company's article, or one deleted since, leaves the line unlinked.
  articles = await _load_schedule_articles(session, company_id, schedule.get("items") or [])
  # The article accounts build_invoice_write_data would accept on a hand-written line. Read before anything is written.
  valid_revenue_accounts = await _load_active_posting_accounts(session, company_id, [a["revenue_account"] for a in articles.values() if a["revenue_account"]])

  def article_of(item: Mapping[str, Any]) -> dict[str, Any] | None:
    return articles.get(str(item["article_id"])) if item.get("article_id") else None

  def line_rate(item: Mapping[str, Any]) -> Any:
    stored = item.get("vat_rate")
    if stored is None:
      stored = (article_of(item) or {}).get("vat_rate")
    return stored if stored is not None and stored in adoptable_rates else vat_rules.rate

  # 2. Amounts (mirrors POST /invoices). Text rows carry no amounts and never book.
  all_items = sorted((dict(item) for item in schedule.get("items") or []), key=_sort_order)
  items = [item for item in all_items if not is_text_line(item)]
  if not items:
    raise RuntimeError(f"schedule {schedule['id']} has no billable items")

  # VAT registration gate (issue #1719): a non-momsregistrerad company books no output VAT, so every line is zeroed.
  not_vat_registered = await _company_vat_registered(session, company_id) is False
  if not_vat_registered:
    for item in items:
      item["vat_rate"] = 0

  # Whole-öre amounts, the rule build_invoice_write_data applies: each line net is rounded, and so are the header sums.
  def line_net(item: Mapping[str, Any]) -> float:
    return round_ore_double(compute_line_net(item["quantity"], item["unit_price"]))

  subtotal = round_ore_double(sum(line_net(item) for item in items))
  vat_amount = 0.0
  for item in items:
    if item.get("vat_rate") is not None and item["vat_rate"] not in allowed_rates:
      raise RuntimeError(f"VAT rate {js_number(to_double(item['vat_rate']))}% not allowed for customer type {customer['customer_type']}")
    vat_amount = round_ore_double(vat_amount + compute_line_vat(line_net(item), line_rate(item)))
  total = round_ore_double(subtotal + vat_amount)

  unique_rates = list(dict.fromkeys(line_rate(item) for item in items))
  is_mixed_rate = len(unique_rates) > 1

  # 3. Dates: invoice_date is Stockholm's calendar day of the run (#58), due_date + payment_terms_days. A consumer's invoice
  #    is due within 50 days and carries no invoice fee (konsumentkreditlagen 2026:1011).
  invoice_date = today_iso_stockholm(now)
  due_date = invoice_due_date(invoice_date, consumer_invoice_terms(int(schedule["payment_terms_days"]), customer["customer_type"], invoice_date))
  if consumer_credit_applies(customer["customer_type"], invoice_date) and any(is_invoice_fee_line(item) for item in items):
    raise RuntimeError("invoice fee line not allowed on an invoice to a private person (konsumentkreditlagen)")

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
      subtotal_sek = sek_of_foreign(subtotal, exchange_rate)
      vat_amount_sek = sek_of_foreign(vat_amount, exchange_rate)
      total_sek = sek_of_foreign(total, exchange_rate)

  # 5. The invoice header, under an id this run generates. An error does not prove the row is absent: it may have landed
  #    with its answer lost (accounted#211). The id settles it, read back first whatever the error: a row under it is this
  #    run's, and the run goes on with it (accounted#213). Absent after a refusal by the database itself, nothing landed or
  #    will: the run is given back and retried. Absent after any other error, or not read, a recording caller keeps the run
  #    held for a person instead of giving it back beside that draft.
  invoice_id = str(uuid4())
  try:
    await _insert_header(
      session,
      durable,
      {
        "id": invoice_id,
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
        # The schedule's Er referens, else the card's Fakturareferens as it is today (crm#1200).
        "your_reference": your_reference_for_new_invoice(schedule.get("your_reference"), customer),
        "our_reference": schedule.get("our_reference"),
        # A schedule has no Märkning of its own: the card's as it is today (crm#1477).
        "invoice_marking": customer_invoice_marking(customer),
        "notes": apply_recurring_placeholders(schedule.get("notes"), placeholder_values),
        # Carried verbatim so cron-spawned invoices book with the schedule's dimension tags.
        "default_dimensions": schedule.get("default_dimensions") or {},
        "document_type": "invoice",
      },
    )
  except Exception as e:
    failure = RuntimeError(f"failed to insert invoice from schedule: {error_text(e) or 'unknown'}")
    landed: bool | None = None
    try:
      landed = await _read_back_header(session, invoice_id, company_id)
    except Exception as read_error:
      op_log.warning("recurring invoice header could not be read back", invoiceId=invoice_id, error=repr(read_error))
    if landed is False and _write_refused(e):
      raise failure from e
    if not landed:
      raise _kept_or_plain(durable, invoice_id, failure) from e
    op_log.warning("recurring invoice insert answered an error but landed; the run goes on with it", invoiceId=invoice_id, error=error_text(e))

  # 6. The items. Text rows keep the manual text-row shape (description only, every amount zero, never booked). An
  #    article's revenue account is used only where build_invoice_write_data would accept it on a hand-written line;
  #    otherwise the line books by VAT treatment.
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
          "article_id": None,
          "article_number": None,
          "revenue_account": None,
        }
      )
      continue
    item_rate = line_rate(item)
    line_total = line_net(item)
    article = article_of(item) or {}
    account = article.get("revenue_account")
    usable = account in valid_revenue_accounts and not (is_balance_sheet_account(account) and item_rate > 0)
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
        "vat_amount": compute_line_vat(line_total, item_rate),
        "dimensions": item.get("dimensions") or {},
        "article_id": article.get("id"),
        "article_number": js_trim(article.get("article_number") or "") or None,
        "revenue_account": account if usable else None,
      }
    )
  try:
    await _insert_lines(session, durable, item_rows)
  except Exception as e:
    failure = RuntimeError(f"failed to insert invoice items: {error_text(e)}")
    if await _remove_unnumbered_draft(session, durable, op_log, invoice_id, "its lines could not be inserted"):
      raise failure from e
    raise _kept_or_plain(durable, invoice_id, failure) from e

  # 7. No number here: finalize, send, mark-sent and Peppol each take it, and the auto-send path below after its guards.
  #    invoice.created follows the number too.

  # 8. Re-fetch with relations so the PDF, email and events have full data.
  complete_invoice = await _maybe_row(
    session, f"SELECT i.*, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items FROM invoices i WHERE i.id = CAST(:id AS uuid)", {"id": invoice_id}
  )
  if complete_invoice is None:
    # The run stops here and its caller releases the claim: this draft must not stay beside the next run's.
    failure = RuntimeError("failed to reload created invoice")
    if await _remove_unnumbered_draft(session, durable, op_log, invoice_id, "it could not be reloaded"):
      raise failure
    raise _kept_or_plain(durable, invoice_id, failure)

  if on_invoice_created is not None:
    # The caller records in a session of its own: this one holds no transaction meanwhile.
    try:
      await _land(session, durable)
      await on_invoice_created(invoice_id)
    except RecurringRecordNotLandedError as err:
      if await _remove_unnumbered_draft(session, durable, op_log, invoice_id, "the schedule did not record it"):
        raise
      # Not confirmed gone: kept, so the caller keeps the schedule held.
      raise RecurringInvoiceKeptError(invoice_id, err) from err
    except Exception as err:
      op_log.warning("recurring invoice kept: its record on the schedule is not confirmed", invoiceId=invoice_id, error=error_text(err))
      raise RecurringInvoiceKeptError(invoice_id, err) from err

  user_id = str(schedule["user_id"])
  auto_sent = False
  warning: str | None = None

  # 9. Auto-send. A failure below keeps the invoice (an unnumbered draft when it stopped before numbering, a numbered draft
  #    after, or issued and booked when only the email failed) and surfaces a Swedish warning on the schedule.
  try:
    if schedule.get("auto_send") and suppress_auto_send:
      op_log.warning("auto-send suppressed by route-level sandbox guard", invoiceId=invoice_id)
      warning = MANUAL_SEND_WARNING
    elif schedule.get("auto_send"):
      try:
        outcome = await _send_invoice_from_schedule(session, durable, company_id, user_id, complete_invoice)
        auto_sent = outcome.sent
        warning = outcome.warning if outcome.warning is not None else (None if outcome.sent else MANUAL_SEND_WARNING)
      except Exception as err:
        op_log.error("auto-send failed for recurring schedule", error=repr(err), invoiceId=invoice_id)
        warning = f"Auto-utskick misslyckades: {error_text(err)}"
        # What the send wrote before it failed stays, as each of its requests did.
        if durable:
          try:
            await session.commit()
          except Exception:
            await session.rollback()

    await event_bus.emit(
      event(
        RecurringInvoiceExecuted(
          schedule_id=str(schedule["id"]), invoice=complete_invoice, auto_sent=auto_sent, warning=warning, company_id=company_id, user_id=user_id
        )
      ),
      session=session,
    )
    await _land(session, durable)
  except Exception as err:
    # The invoice is in place and, for a caller that recorded it, the schedule has moved on: not a run to retry.
    if durable:
      raise RecurringInvoiceKeptError(invoice_id, err) from err
    raise

  return ExecuteResult(invoice_id=invoice_id, invoice_number=complete_invoice.get("invoice_number"), auto_sent=auto_sent, warning=warning)


async def _send_invoice_from_schedule(session: AsyncSession, durable: bool, company_id: str, user_id: str, invoice: dict[str, Any]) -> _AutoSendOutcome:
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
  refused = issuable(invoice, company)
  if refused is not None:
    _log.warning("recurring schedule cannot auto-send", invoiceId=invoice_id, code=refused.code, **(refused.details or {}))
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

  # The F-series number is taken here, at the point the send route takes it: every stop above leaves an unnumbered draft
  # that can be deleted with no gap (crm#1285). Sets invoice["invoice_number"].
  try:
    await ensure_invoice_number(session, company_id, invoice)
  except Exception as err:
    _log.error("failed to assign invoice number for recurring auto-send", error=repr(err), invoiceId=invoice_id)
    # The series refusal used up nothing and is a sentence the company can act on: it names where the series continues.
    return _AutoSendOutcome(sent=False, warning=f"{MANUAL_SEND_WARNING} {err.message}" if isinstance(err, InvoiceNumberSeriesBehindError) else None)
  # Numbered from here on: invoice.created fires now, as it does at finalize.
  await event_bus.emit(event(InvoiceCreated(invoice=invoice, company_id=company_id, user_id=user_id)), session=session)
  await _land(session, durable)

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
  # Durable before the email leaves: the customer never holds an invoice the ledger does not have.
  await _land(session, durable)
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
  await _land(session, durable)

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
    await emit_invoice_sent(session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, log=_log)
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

  await emit_invoice_sent(session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, log=_log)

  if follow_up_warnings:
    return _AutoSendOutcome(sent=True, warning=f"Fakturan skickades, men: {' '.join(follow_up_warnings)}")
  return _AutoSendOutcome(sent=True)
