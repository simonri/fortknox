"""Port of src/lib/invoices/__tests__/recurring-schedule-service.test.ts: the pure date helpers, and
execute_recurring_schedule over real schedule, invoice and delivery rows.

Accounted queued a Supabase answer per query and mocked the modules around the send (react-pdf, the payment link,
the email service, the sandbox guard, the capability check, ensureInvoiceNumber, createInvoiceJournalEntry). Here the
rows are real and the same seams are faked: the template render (render_spy), the payment link, the email service
(email_service), the capability check and, where a case scripts a refusal, the journal entry. What the TS read off
the captured .insert/.update payloads is read back from the rows. Numbers are the company's real F-series ('F-001'
where the TS mock answered 'F-1').

The cases with an on_invoice_created hook run in `durable`, a session whose commits and rollbacks are savepoints of the
test's transaction: a recording run is committed step by step. A scripted database error is a real one, raised by a
trigger with that SQLSTATE."""

import json
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.dimensions.errors import DimensionValidationError, MandatoryDimensionMissingError
from api.events.bus import event_bus
from api.invoices import issue_and_book, recurring_schedule_service
from api.invoices.numbering import InvoiceNumberSeriesBehindError
from api.invoices.recurring_schedule_service import (
  MANUAL_SEND_WARNING,
  RecurringInvoiceKeptError,
  RecurringRecordNotLandedError,
  compute_initial_run_date,
  compute_next_run_date,
  execute_recurring_schedule,
  get_stockholm_date_hour,
  roll_next_run_date_forward,
)
from api.mailer.service import SendEmailResult
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.fixtures.pg import seed_company as seed_other_company
from api.tests.invoicing.conftest import FakeEmailService, RenderSpy, insert_customer, upsert_settings
from api.tests.invoicing.test_recurring_routes import insert_schedule
from api.tests.invoicing.test_recurring_run_and_cron import load_schedule
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = datetime(2026, 7, 6, 6, 30, tzinfo=UTC)


# ── computeNextRunDate ───────────────────────────────────────────────────────────────────────────────────────────


class TestComputeNextRunDate:
  def test_advances_day_15_from_january_to_february(self) -> None:
    assert compute_next_run_date(date(2026, 1, 15), 15) == "2026-02-15"

  def test_clamps_day_31_to_last_day_of_february_non_leap(self) -> None:
    assert compute_next_run_date(date(2027, 1, 31), 31) == "2027-02-28"

  def test_clamps_day_31_to_last_day_of_february_in_a_leap_year(self) -> None:
    assert compute_next_run_date(date(2028, 1, 31), 31) == "2028-02-29"

  def test_rolls_into_the_next_year_correctly(self) -> None:
    assert compute_next_run_date(date(2026, 12, 15), 15) == "2027-01-15"

  def test_clamps_day_31_to_30_in_30_day_months_april(self) -> None:
    assert compute_next_run_date(date(2026, 3, 31), 31) == "2026-04-30"

  def test_rejects_invalid_day_of_month(self) -> None:
    with pytest.raises(ValueError):
      compute_next_run_date(date.today(), 0)
    with pytest.raises(ValueError):
      compute_next_run_date(date.today(), 32)

  def test_advances_a_quarter_with_interval_3(self) -> None:
    assert compute_next_run_date(date(2026, 1, 15), 15, 3) == "2026-04-15"

  def test_advances_a_quarter_across_the_year_boundary(self) -> None:
    assert compute_next_run_date(date(2026, 11, 15), 15, 3) == "2027-02-15"

  def test_clamps_day_31_when_a_quarterly_step_lands_in_february(self) -> None:
    assert compute_next_run_date(date(2026, 11, 30), 31, 3) == "2027-02-28"

  def test_advances_a_full_year_with_interval_12_keeping_leap_day_clamp(self) -> None:
    assert compute_next_run_date(date(2028, 2, 29), 29, 12) == "2029-02-28"

  def test_rejects_invalid_interval_months(self) -> None:
    for interval in (0, 13, 1.5):
      with pytest.raises(ValueError):
        compute_next_run_date(date.today(), 15, interval)  # type: ignore[arg-type]


# ── rollNextRunDateForward ───────────────────────────────────────────────────────────────────────────────────────


class TestRollNextRunDateForward:
  today = date(2026, 7, 6)

  def test_monthly_rolls_a_stale_date_to_the_next_occurrence_on_or_after_today(self) -> None:
    assert roll_next_run_date_forward("2026-07-05", self.today, 5, 1, allow_today=True) == "2026-08-05"
    assert roll_next_run_date_forward("2026-05-15", self.today, 15, 1, allow_today=True) == "2026-07-15"

  def test_monthly_allow_today_keeps_an_occurrence_landing_on_today(self) -> None:
    assert roll_next_run_date_forward("2026-06-06", self.today, 6, 1, allow_today=True) == "2026-07-06"

  def test_monthly_default_strictly_future_skips_today(self) -> None:
    assert roll_next_run_date_forward("2026-06-06", self.today, 6, 1) == "2026-08-06"

  def test_quarterly_preserves_the_month_phase_across_a_missed_run(self) -> None:
    # Jan 15 quarterly run missed; today is Jul 6 -> Jul 15, NOT Feb/Aug 15.
    assert roll_next_run_date_forward("2026-01-15", self.today, 15, 3, allow_today=True) == "2026-07-15"
    # Apr 5 missed -> Jul 5 already past today -> Oct 5.
    assert roll_next_run_date_forward("2026-04-05", self.today, 5, 3, allow_today=True) == "2026-10-05"

  def test_yearly_rolls_a_missed_run_a_whole_year_forward(self) -> None:
    assert roll_next_run_date_forward("2026-03-01", self.today, 1, 12, allow_today=True) == "2027-03-01"

  def test_keeps_a_future_anchor_as_is_day_edit_within_the_anchor_month(self) -> None:
    # Quarterly schedule anchored on Oct; day edited to 20 -> stays in Oct.
    assert roll_next_run_date_forward("2026-10-15", self.today, 20, 3) == "2026-10-20"

  def test_re_derives_the_day_from_day_of_month_when_the_anchor_was_clamped(self) -> None:
    assert roll_next_run_date_forward("2026-02-28", self.today, 31, 1, allow_today=True) == "2026-07-31"

  def test_clamps_per_month_while_stepping_quarterly_day_31_through_february(self) -> None:
    assert roll_next_run_date_forward("2026-11-30", date(2027, 2, 10), 31, 3, allow_today=True) == "2027-02-28"

  def test_rejects_malformed_anchors_and_invalid_cadence(self) -> None:
    for args in (("2026-1-5", 5, 1), ("2026-01-05", 5, 0), ("2026-01-05", 0, 1)):
      with pytest.raises(ValueError):
        roll_next_run_date_forward(args[0], self.today, args[1], args[2])

  def test_rejects_calendar_invalid_anchors_that_pass_the_shape_regex(self) -> None:
    for anchor, day in (("2026-13-05", 5), ("2026-00-05", 5), ("2026-02-31", 31), ("2026-04-00", 5)):
      with pytest.raises(ValueError):
        roll_next_run_date_forward(anchor, self.today, day, 1)

  def test_rejects_fractional_day_of_month(self) -> None:
    with pytest.raises(ValueError):
      roll_next_run_date_forward("2026-01-05", self.today, 5.5, 1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
      compute_next_run_date(self.today, 15.5)  # type: ignore[arg-type]


# ── computeInitialRunDate ────────────────────────────────────────────────────────────────────────────────────────


class TestComputeInitialRunDate:
  def test_picks_this_month_when_day_of_month_is_in_the_future(self) -> None:
    assert compute_initial_run_date(datetime(2026, 5, 5, tzinfo=UTC), 15) == "2026-05-15"

  def test_picks_today_when_day_of_month_is_today(self) -> None:
    assert compute_initial_run_date(datetime(2026, 5, 15, tzinfo=UTC), 15) == "2026-05-15"

  def test_picks_next_month_when_day_of_month_is_in_the_past(self) -> None:
    assert compute_initial_run_date(datetime(2026, 5, 20, tzinfo=UTC), 15) == "2026-06-15"

  def test_honours_start_date_override(self) -> None:
    assert compute_initial_run_date(datetime(2026, 5, 20, tzinfo=UTC), 15, "2027-01-01") == "2027-01-01"

  def test_clamps_day_31_in_february_when_picking_this_month(self) -> None:
    assert compute_initial_run_date(datetime(2027, 2, 10, tzinfo=UTC), 31) == "2027-02-28"

  def test_reads_today_on_stockholms_calendar_not_utcs(self) -> None:
    # 2026-05-14 22:30 UTC is already 2026-05-15 00:30 in Stockholm (CEST): day 14 has passed there, so the first run is
    # next month, not a date the start_date validation would call past.
    now = datetime(2026, 5, 14, 22, 30, tzinfo=UTC)
    assert compute_initial_run_date(now, 14) == "2026-06-14"
    assert compute_initial_run_date(now, 15) == "2026-05-15"

  @pytest.mark.parametrize("day_of_month", [0, 32])
  def test_rejects_an_invalid_day_of_month(self, day_of_month: int) -> None:
    with pytest.raises(ValueError, match="day_of_month"):
      compute_initial_run_date(datetime(2026, 5, 5, tzinfo=UTC), day_of_month)


# ── getStockholmDateHour ─────────────────────────────────────────────────────────────────────────────────────────


class TestGetStockholmDateHour:
  def test_applies_summer_offset_cest_utc_plus_2(self) -> None:
    assert get_stockholm_date_hour(datetime(2026, 7, 6, 6, tzinfo=UTC)) == ("2026-07-06", 8)

  def test_applies_winter_offset_cet_utc_plus_1(self) -> None:
    assert get_stockholm_date_hour(datetime(2026, 1, 15, 6, tzinfo=UTC)) == ("2026-01-15", 7)

  def test_rolls_the_date_forward_across_the_local_midnight_boundary(self) -> None:
    assert get_stockholm_date_hour(datetime(2026, 7, 6, 22, 30, tzinfo=UTC)) == ("2026-07-07", 0)

  def test_reports_hour_23_never_24_late_in_the_local_day(self) -> None:
    assert get_stockholm_date_hour(datetime(2026, 7, 6, 21, tzinfo=UTC)) == ("2026-07-06", 23)


# ── shared rows ──────────────────────────────────────────────────────────────────────────────────────────────────


COMPANY: dict[str, Any] = {
  "company_name": "Exempelbolaget Sverige",
  "accounting_method": "accrual",
  "entity_type": "aktiebolag",
  "org_number": "556016-0680",
  "bankgiro": "123-4567",
  "vat_registered": True,
  "vat_number": "SE556016068001",
  "invoice_prefix": "F-",
  "address_line1": "Testgatan 1",
  "postal_code": "111 22",
  "city": "Stockholm",
  "invoice_email_cc_addresses": ["fixed-copy@test.se"],
  "invoice_email_bcc_addresses": ["fixed-archive@test.se"],
}

CONSULTING = {"description": "Konsulttimmar", "quantity": 10, "unit": "tim", "unit_price": 1000, "vat_rate": 25}


async def seed_company(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> None:
  await upsert_settings(session, company, user.id, **{**COMPANY, **overrides})
  await insert_fiscal_period(session, user.id, company)


async def make_schedule(session: AsyncSession, company: UUID, user: User, customer: UUID, items: list[dict[str, Any]] | None = None, **columns: Any) -> UUID:
  """makeSchedule: day 6, send hour 8, 30 days' terms, SEK, due 2026-07-06, never run."""
  values: dict[str, Any] = {
    "day_of_month": 6,
    "send_hour": 8,
    "payment_terms_days": 30,
    "currency": "SEK",
    "next_run_date": date(2026, 7, 6),
    "generated_count": 0,
    **columns,
  }
  if isinstance(values.get("default_dimensions"), dict):
    values["default_dimensions"] = json.dumps(values["default_dimensions"])
  return await insert_schedule(session, company, user, customer, items=items if items is not None else [CONSULTING], **values)


async def invoice_of(session: AsyncSession, invoice_id: str) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM invoices WHERE id = :i"), {"i": UUID(invoice_id)})).mappings().one())


async def items_of(session: AsyncSession, invoice_id: str) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :i ORDER BY sort_order"), {"i": UUID(invoice_id)})
  return [dict(r) for r in rows.mappings().all()]


async def company_invoices(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM invoices WHERE company_id = :c"), {"c": company})).mappings().all()]


def refuse_reads(monkeypatch: pytest.MonkeyPatch, fragment: str) -> None:
  """The service's select_one fails in the database for a statement holding `fragment`."""
  real = recurring_schedule_service.select_one

  async def select_one(session: AsyncSession, sql: str, values: dict[str, Any]) -> Any:
    return await real(session, "SELECT 1 / 0 AS boom" if fragment in sql else sql, {} if fragment in sql else values)

  monkeypatch.setattr(recurring_schedule_service, "select_one", select_one)


async def refuse_inserts(session: AsyncSession, table: str, message: str, code: str) -> None:
  """Every INSERT into `table` is refused by a trigger with this message and SQLSTATE."""
  name = f"refuse_{uuid4().hex[:8]}"
  await session.execute(
    text(f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}' USING ERRCODE = '{code}'; END $$")
  )
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()"))


async def deliveries_of(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM invoice_deliveries WHERE company_id = :c"), {"c": company})).mappings().all()]


# ── executeRecurringSchedule auto-send ───────────────────────────────────────────────────────────────────────────


class Send:
  """The mocks around the send: call order across the payment link, the render, the booking and the email; the
  payment link's behavior; the booking's override; the sandbox lookups."""

  def __init__(self) -> None:
    self.order: list[str] = []
    self.link_calls: list[dict[str, Any]] = []
    self.link_url: str | None = None
    self.link_failure: str | None = None
    self.book: Callable[..., Any] | None = None
    self.book_calls = 0
    self.sandbox_calls = 0
    self.sent_events: list[Any] = []


@pytest.fixture
def send(monkeypatch: pytest.MonkeyPatch, render_spy: RenderSpy, email_service: FakeEmailService) -> Send:
  spies = Send()
  render_spy.buffer = b"%PDF-1.4\n%fake-pdf\n"

  async def payment_link(session: AsyncSession, company_id: str, user_id: str, invoice: dict[str, Any], log: Any, opts: Any = None) -> dict[str, Any]:
    spies.order.append("payment_link")
    spies.link_calls.append({"company_id": company_id, "user_id": user_id, "invoice_id": str(invoice["id"])})
    if spies.link_url is not None:
      invoice["payment_link_url"] = spies.link_url
    return {"failure": spies.link_failure}

  async def entitled(*_args: Any) -> bool:
    return True

  real_render = render_spy.__call__

  def render(props: Any) -> bytes:
    spies.order.append("render")
    return real_render(props)

  from api.invoices import pdf_template

  monkeypatch.setattr(pdf_template, "render_invoice_pdf_document", render)

  real_book = issue_and_book.create_invoice_journal_entry

  async def book(*args: Any, **kwargs: Any) -> Any:
    spies.order.append("book")
    spies.book_calls += 1
    if spies.book is not None:
      return await spies.book(*args, **kwargs)
    return await real_book(*args, **kwargs)

  real_send_email = email_service.send_email

  async def send_email(options: Any) -> Any:
    spies.order.append("email")
    return await real_send_email(options)

  real_sandbox = onboarding_service.is_sandbox_company

  async def sandbox(session: AsyncSession, company_id: Any) -> bool:
    spies.sandbox_calls += 1
    return await real_sandbox(session, company_id)

  async def on_sent(payload: Any, _session: Any = None) -> None:
    spies.sent_events.append(payload)

  monkeypatch.setattr(recurring_schedule_service, "apply_payment_link_to_invoice", payment_link)
  monkeypatch.setattr(recurring_schedule_service.capabilities, "has_capability", entitled)
  monkeypatch.setattr(issue_and_book, "create_invoice_journal_entry", book)
  monkeypatch.setattr(email_service, "send_email", send_email)
  monkeypatch.setattr(onboarding_service, "is_sandbox_company", sandbox)
  unsubscribe = event_bus.on("invoice.sent", on_sent)
  yield spies  # type: ignore[misc]
  unsubscribe()


async def auto_send_schedule(session: AsyncSession, company: UUID, user: User, *, email: str = "kund@test.se", **settings: Any) -> UUID:
  await seed_company(session, company, user, **settings)
  customer = await insert_customer(
    session,
    company,
    user.id,
    "Kund ÅÄÖ AB",
    email=email,
    customer_type="swedish_business",
    country="SE",
    address_line1="Kundgatan 2",
    postal_code="222 33",
    city="Lund",
  )
  return await make_schedule(session, company, user, customer, auto_send=True, name="Monthly retainer")


@pytest.mark.asyncio
class TestExecuteRecurringScheduleAutoSend:
  async def test_refuses_to_spawn_when_the_vat_registration_cannot_be_read_instead_of_taking_the_company_for_registered(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    schedule = await load_schedule(session, await auto_send_schedule(session, company, user))
    refuse_reads(monkeypatch, "SELECT vat_registered")
    with pytest.raises(RuntimeError, match="VAT registration read failed"):
      await execute_recurring_schedule(session, schedule, TODAY)
    assert await company_invoices(session, company) == []
    assert email_service.sent == []

  async def test_stores_ore_exact_line_and_header_amounts_for_a_three_decimal_unit_price(
    self, session: AsyncSession, company: UUID, user: User, send: Send
  ) -> None:
    # The same rule as build_invoice_write_data: the line net is whole öre and the header sums are rounded.
    schedule = await load_schedule(session, await auto_send_schedule(session, company, user))
    schedule["items"][0].update(quantity=3, unit_price=33.333, vat_rate=25)
    result = await execute_recurring_schedule(session, schedule, TODAY)
    invoice = await invoice_of(session, result.invoice_id)
    assert (invoice["subtotal"], invoice["vat_amount"], invoice["total"], invoice["remaining_amount"]) == (100, 25, 125, 125)
    [item] = await items_of(session, result.invoice_id)
    assert (item["line_total"], item["vat_amount"]) == (100, 25)

  @pytest.mark.parametrize(
    ("own", "expected"),
    [
      pytest.param(None, "KST 4410", id="from the customer card when the schedule states none (crm#1200)"),
      pytest.param("Anna Andersson", "Anna Andersson", id="the schedule's own over the customer card"),
    ],
  )
  async def test_takes_er_referens(self, session: AsyncSession, company: UUID, user: User, send: Send, own: str | None, expected: str) -> None:
    # Read at each run, so a card change reaches the next invoice.
    s = await auto_send_schedule(session, company, user)
    await session.execute(text("UPDATE customers SET invoice_reference = 'KST 4410' WHERE company_id = :c"), {"c": company})
    result = await execute_recurring_schedule(session, {**await load_schedule(session, s), "your_reference": own}, TODAY)
    assert (await invoice_of(session, result.invoice_id))["your_reference"] == expected

  async def test_takes_markning_from_the_customer_card(self, session: AsyncSession, company: UUID, user: User, send: Send) -> None:
    # crm#1477: a schedule has no Märkning of its own; read at each run like Er referens.
    s = await auto_send_schedule(session, company, user)
    await session.execute(text("UPDATE customers SET invoice_marking = '4500012345' WHERE company_id = :c"), {"c": company})
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert (await invoice_of(session, result.invoice_id))["invoice_marking"] == "4500012345"

  async def test_creates_a_payment_link_before_rendering_and_passes_its_qr_to_the_pdf(
    self, session: AsyncSession, company: UUID, user: User, send: Send, render_spy: RenderSpy, email_service: FakeEmailService
  ) -> None:
    s = await auto_send_schedule(session, company, user)
    send.link_url = "https://pay.example/x"
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert (result.auto_sent, result.warning) == (True, None)
    [mail] = email_service.sent
    assert (mail.cc, mail.bcc) == (["fixed-copy@test.se"], ["fixed-archive@test.se"])
    assert send.link_calls == [{"company_id": str(company), "user_id": str(user.id), "invoice_id": result.invoice_id}]
    # Link applied BEFORE the render so the email button and PDF QR carry it.
    assert send.order.index("payment_link") < send.order.index("render")
    # The one QR resolved from the renderable copy (status overridden to 'sent'): the company's bankgiro has a wrong
    # check digit and there is no Swish, so auto prints the link the send just created.
    props = render_spy.last
    assert (props.invoice["payment_link_url"], props.invoice["status"]) == ("https://pay.example/x", "sent")
    assert props.payment_qr is not None and props.payment_qr.kind == "payment_link"
    assert (props.payment_qr.image_data_url or "").startswith("data:image/png;base64,")
    assert [a.filename for a in mail.attachments] == [f"Exempelbolaget Sverige x Kund ÅÄÖ AB Faktura nr {result.invoice_number} 20260706.pdf"]

  async def test_a_payment_link_failure_never_blocks_the_send(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService
  ) -> None:
    s = await auto_send_schedule(session, company, user)
    send.link_failure = "Stripe nere"
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert (result.auto_sent, result.warning) == (True, None)
    assert len(email_service.sent) == 1

  async def test_does_not_reserve_a_delivery_when_the_customer_email_is_blank(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService
  ) -> None:
    s = await auto_send_schedule(session, company, user, email="   ")
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.auto_sent is False
    assert result.warning is not None and "Auto-utskick misslyckades" in result.warning
    assert await deliveries_of(session, company) == []
    assert email_service.sent == []

  async def test_keeps_the_invoice_a_draft_when_the_registered_company_has_no_vat_number(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService
  ) -> None:
    s = await auto_send_schedule(session, company, user, vat_registered=True, vat_number=None)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.auto_sent is False
    assert result.warning is not None and "Auto-utskick misslyckades" in result.warning
    assert await deliveries_of(session, company) == []
    assert email_service.sent == []
    assert (await invoice_of(session, result.invoice_id))["status"] == "draft"

  async def test_does_not_reserve_an_auto_send_delivery_when_configured_recipients_exceed_the_limit(
    self, session: AsyncSession, company: UUID, user: User, send: Send, render_spy: RenderSpy, email_service: FakeEmailService
  ) -> None:
    s = await auto_send_schedule(
      session, company, user, invoice_email_cc_addresses=[f"fixed-{i}@example.test" for i in range(20)], invoice_email_bcc_addresses=[]
    )
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.auto_sent is False
    assert result.warning is not None
    assert await deliveries_of(session, company) == []
    assert render_spy.calls == []
    assert email_service.sent == []

  async def test_never_auto_sends_from_a_sandbox_company_invoice_stays_an_unnumbered_draft(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService
  ) -> None:
    s = await auto_send_schedule(session, company, user, is_sandbox=True)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.invoice_id
    assert result.auto_sent is False
    assert result.warning is not None and "Auto-utskick misslyckades" in result.warning
    assert email_service.sent == []
    assert send.link_calls == []
    assert send.book_calls == 0
    invoice = await invoice_of(session, result.invoice_id)
    assert (invoice["status"], invoice["invoice_number"], result.invoice_number) == ("draft", None, None)

  async def test_books_the_invoice_before_the_email_leaves(self, session: AsyncSession, company: UUID, user: User, send: Send) -> None:
    s = await auto_send_schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.auto_sent is True
    assert send.book_calls == 1
    assert send.order.index("book") < send.order.index("email")
    invoice = await invoice_of(session, result.invoice_id)
    assert invoice["status"] == "sent"
    assert invoice["journal_entry_id"] is not None

  @pytest.mark.parametrize(
    ("refusal", "fragments"),
    [
      pytest.param(
        lambda: MandatoryDimensionMissingError([{"account_number": "3001", "sie_dim_no": "6", "dimension_name": "Projekt"}]),
        ["Konto 3001 kräver Projekt"],
        id="a required dimension on the revenue account",
      ),
      pytest.param(
        lambda: DimensionValidationError([{"sie_dim_no": "6", "code": "P009", "reason": "archived_value"}]),
        # Fragments, not the whole sentence: the engine's wording names the dimension once the dimension
        # error-message change lands, and this case must hold either way.
        ['"P009"', "arkiverat"],
        id="a schedule tag whose value has since been archived",
      ),
    ],
  )
  async def test_stops_the_send_no_email_the_invoice_back_to_draft_the_reason_on_the_schedule(
    self,
    session: AsyncSession,
    company: UUID,
    user: User,
    send: Send,
    email_service: FakeEmailService,
    refusal: Callable[[], Exception],
    fragments: list[str],
  ) -> None:
    s = await auto_send_schedule(session, company, user)

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
      raise refusal()

    send.book = refuse
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.auto_sent is False
    warning = result.warning or ""
    assert f"Auto-utskick stoppades: faktura {result.invoice_number} kunde inte bokföras" in warning
    for fragment in fragments:
      assert fragment in warning
    assert "ligger kvar som utkast" in warning
    assert email_service.sent == []
    assert [d["status"] for d in await deliveries_of(session, company)] != ["sent"]
    invoice = await invoice_of(session, result.invoice_id)
    assert (invoice["status"], invoice["journal_entry_id"]) == ("draft", None)
    assert send.sent_events == []

  async def test_no_open_fiscal_period_for_the_invoice_date_stops_the_send_the_same_way(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService
  ) -> None:
    s = await auto_send_schedule(session, company, user)

    async def no_period(*_args: Any, **_kwargs: Any) -> Any:
      return None

    send.book = no_period
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.auto_sent is False
    assert "Ingen öppen bokföringsperiod" in (result.warning or "")
    assert email_service.sent == []

  async def test_an_email_that_fails_after_issuing_leaves_the_invoice_issued_and_booked_archives_its_pdf_and_says_so(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService
  ) -> None:
    email_service.result = SendEmailResult(success=False, provider="resend", error="SMTP down")
    s = await auto_send_schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.auto_sent is False
    assert f"Faktura {result.invoice_number} är utfärdad och bokförd men e-postmeddelandet kunde inte skickas" in (result.warning or "")
    # No rollback: the verifikat is posted, so the invoice stays issued.
    invoice = await invoice_of(session, result.invoice_id)
    assert invoice["status"] == "sent"
    assert invoice["journal_entry_id"] is not None
    # Finished like mark-sent: the PDF is archived as underlag on the verifikat.
    archived = (
      await session.execute(
        text("SELECT mime_type, user_id FROM document_attachments WHERE company_id = :c AND journal_entry_id = :j"),
        {"c": company, "j": invoice["journal_entry_id"]},
      )
    ).all()
    assert [(a.mime_type, a.user_id) for a in archived] == [("application/pdf", user.id)]

  async def test_with_nothing_booked_deferred_booking_a_failed_email_puts_the_draft_back_and_keeps_the_manual_send_warning(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService
  ) -> None:
    email_service.result = SendEmailResult(success=False, provider="resend", error="SMTP down")
    s = await auto_send_schedule(session, company, user, defer_invoice_booking=True)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.auto_sent is False
    assert result.warning == "Auto-utskick misslyckades: fakturan finns som utkast och kan skickas manuellt."
    invoice = await invoice_of(session, result.invoice_id)
    assert (invoice["status"], invoice["journal_entry_id"]) == ("draft", None)
    linked = await session.scalar(text("SELECT count(*) FROM document_attachments WHERE company_id = :c AND journal_entry_id IS NOT NULL"), {"c": company})
    assert linked == 0

  async def test_deferred_booking_sends_without_a_verifikat_like_every_other_issue_path(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService
  ) -> None:
    s = await auto_send_schedule(session, company, user, defer_invoice_booking=True)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert result.auto_sent is True
    assert send.book_calls == 0
    assert len(email_service.sent) == 1

  async def test_route_level_suppress_auto_send_skips_the_send_path_without_relying_on_the_internal_chokepoint(
    self, session: AsyncSession, company: UUID, user: User, send: Send, email_service: FakeEmailService
  ) -> None:
    # Defence in depth (ASVS V2.3): the flag comes from the route's own sandbox resolution, so sending is suppressed
    # even before the service-internal sandbox check runs. Invoice creation is unaffected.
    s = await auto_send_schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY, suppress_auto_send=True)
    assert result.invoice_id
    assert result.auto_sent is False
    assert result.warning == MANUAL_SEND_WARNING
    assert email_service.sent == []
    # The suppress branch bails before the email chokepoint entirely.
    assert send.sandbox_calls == 0
    assert send.book_calls == 0


# ── numbering follows issue, not spawn (crm#1285) ───────────────────────────────────────────────────────────────


class Numbering:
  """The numbers the run took and the invoice events it emitted, with the invoice number each event carried."""

  def __init__(self) -> None:
    self.refusal: Exception | None = None
    self.taken = 0
    self.created: list[str | None] = []
    self.executed: list[str | None] = []


@pytest.fixture
def numbering(monkeypatch: pytest.MonkeyPatch, send: Send) -> Iterator[Numbering]:
  spy = Numbering()
  real_number = recurring_schedule_service.ensure_invoice_number
  real_reserve = recurring_schedule_service.reserve_invoice_delivery

  async def ensure(*args: Any) -> str:
    send.order.append("number")
    spy.taken += 1
    if spy.refusal is not None:
      raise spy.refusal
    return await real_number(*args)

  async def reserve(*args: Any, **kwargs: Any) -> str:
    send.order.append("reserve")
    return await real_reserve(*args, **kwargs)

  async def on_created(payload: Any, _session: Any = None) -> None:
    spy.created.append(payload.invoice["invoice_number"])

  async def on_executed(payload: Any, _session: Any = None) -> None:
    spy.executed.append(payload.invoice["invoice_number"])

  monkeypatch.setattr(recurring_schedule_service, "ensure_invoice_number", ensure)
  monkeypatch.setattr(recurring_schedule_service, "reserve_invoice_delivery", reserve)
  offs = [event_bus.on("invoice.created", on_created), event_bus.on("recurring_invoice.executed", on_executed)]
  yield spy
  for off in offs:
    off()


@pytest.mark.asyncio
class TestNumberingFollowsIssueNotSpawn:
  async def test_a_draft_without_auto_send_is_created_unnumbered_no_number_taken_no_invoice_created(
    self, session: AsyncSession, company: UUID, user: User, numbering: Numbering
  ) -> None:
    schedule = {**await load_schedule(session, await auto_send_schedule(session, company, user)), "auto_send": False}
    result = await execute_recurring_schedule(session, schedule, TODAY)
    assert (await invoice_of(session, result.invoice_id))["invoice_number"] is None
    assert numbering.taken == 0
    assert (result.invoice_number, result.auto_sent, result.warning) == (None, False, None)
    # Removable with no gap: nothing was issued, so nothing announces it.
    assert (numbering.created, numbering.executed) == ([], [None])

  async def test_auto_send_takes_the_number_after_the_delivery_reservation_before_the_payment_link_and_the_pdf(
    self, session: AsyncSession, company: UUID, user: User, send: Send, numbering: Numbering
  ) -> None:
    s = await auto_send_schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert (result.auto_sent, result.invoice_number) == (True, "F-001")
    assert numbering.taken == 1
    assert [step for step in send.order if step in ("reserve", "number", "payment_link", "render")][:4] == ["reserve", "number", "payment_link", "render"]
    assert numbering.created == ["F-001"]

  async def test_an_auto_send_stopped_by_a_guard_before_numbering_leaves_an_unnumbered_draft(
    self, session: AsyncSession, company: UUID, user: User, numbering: Numbering
  ) -> None:
    s = await auto_send_schedule(session, company, user, email="")
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert (result.auto_sent, result.invoice_number) == (False, None)
    assert "Auto-utskick misslyckades" in (result.warning or "")
    assert (numbering.taken, numbering.created) == (0, [])

  async def test_a_series_refusal_stops_the_auto_send_with_its_own_sentence_before_anything_is_printed(
    self, session: AsyncSession, company: UUID, user: User, send: Send, numbering: Numbering, render_spy: RenderSpy, email_service: FakeEmailService
  ) -> None:
    refusal = InvoiceNumberSeriesBehindError({"prefix": "", "highest_number": 21, "first_allowed": 22})
    numbering.refusal = refusal
    s = await auto_send_schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY)
    assert (result.auto_sent, result.invoice_number) == (False, None)
    assert "Auto-utskick misslyckades" in (result.warning or "")
    assert refusal.message in (result.warning or "")
    assert (send.link_calls, render_spy.calls, email_service.sent, numbering.created) == ([], [], [], [])


# ── executeRecurringSchedule line VAT follows the customer (crm#1285) ────────────────────────────────────────────


@pytest.mark.asyncio
class TestExecuteRecurringScheduleLineVatFollowsTheCustomer:
  """A foreign business customer's default set is a single 0 % (huvudregeln, ML 6 kap. 33 §: a B2B service is taxed where
  the buyer is established). A stored line rate is adopted only inside that default set, the invoice editor's rule, so
  the dialog's former hardcoded 25 no longer lands under an export or reverse-charge header."""

  NON_EU: dict[str, Any] = {"customer_type": "non_eu_business", "country": "GB"}
  EU: dict[str, Any] = {"customer_type": "eu_business", "vat_number": "DE123456789", "vat_number_validated": True, "country": "DE"}
  DOMESTIC: dict[str, Any] = {"customer_type": "swedish_business", "country": "SE"}

  async def _schedule(self, session: AsyncSession, company: UUID, user: User, customer: dict[str, Any], *vat_rates: int | None) -> dict[str, Any]:
    await seed_company(session, company, user)
    items = [{"description": f"Rad {n}", "quantity": 10, "unit": "st", "unit_price": 1000, "vat_rate": rate} for n, rate in enumerate(vat_rates, 1)]
    s = await make_schedule(session, company, user, await insert_customer(session, company, user.id, "Kund", **customer), items=items, name="Monthly retainer")
    return await load_schedule(session, s)

  async def test_bills_a_stored_25_percent_line_to_a_non_eu_business_at_0_under_the_export_header(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    result = await execute_recurring_schedule(session, await self._schedule(session, company, user, self.NON_EU, 25), TODAY)
    invoice = await invoice_of(session, result.invoice_id)
    assert (invoice["vat_treatment"], invoice["moms_ruta"], invoice["vat_rate"], invoice["vat_amount"]) == ("export", "40", 0, 0)
    assert (invoice["subtotal"], invoice["total"]) == (10000, 10000)
    assert [(i["vat_rate"], i["vat_amount"]) for i in await items_of(session, result.invoice_id)] == [(0, 0)]

  async def test_bills_a_stored_12_percent_line_to_a_validated_eu_business_at_0_under_reverse_charge(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    result = await execute_recurring_schedule(session, await self._schedule(session, company, user, self.EU, 12), TODAY)
    invoice = await invoice_of(session, result.invoice_id)
    assert (invoice["vat_rate"], invoice["vat_amount"], invoice["vat_treatment"], invoice["moms_ruta"]) == (0, 0, "reverse_charge", "39")
    assert [(i["vat_rate"], i["vat_amount"]) for i in await items_of(session, result.invoice_id)] == [(0, 0)]

  async def test_keeps_a_domestic_customers_stored_rates_and_gives_a_null_line_the_25_percent_default(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    result = await execute_recurring_schedule(session, await self._schedule(session, company, user, self.DOMESTIC, 25, 12, None), TODAY)
    assert [i["vat_rate"] for i in await items_of(session, result.invoice_id)] == [25, 12, 25]
    invoice = await invoice_of(session, result.invoice_id)
    # Mixed rates: no header rate.
    assert (invoice["vat_treatment"], invoice["moms_ruta"], invoice["vat_rate"], invoice["vat_amount"]) == ("standard_25", "05", None, 2500 + 1200 + 2500)

  async def test_still_throws_for_a_rate_that_is_not_a_swedish_vat_rate(self, session: AsyncSession, company: UUID, user: User) -> None:
    schedule = await self._schedule(session, company, user, self.EU, 10)
    with pytest.raises(RuntimeError, match=r"VAT rate 10% not allowed"):
      await execute_recurring_schedule(session, schedule, TODAY, suppress_auto_send=True)
    assert await company_invoices(session, company) == []


# ── executeRecurringSchedule foreign-currency rate fetch ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestExecuteRecurringScheduleForeignCurrency:
  async def _schedule(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    await seed_company(session, company, user)
    customer = await insert_customer(session, company, user.id, "Kund AB", customer_type="swedish_business", country="SE")
    return await make_schedule(
      session,
      company,
      user,
      customer,
      items=[{"description": "Konsulttimmar", "quantity": 10, "unit": "tim", "unit_price": 100, "vat_rate": 25}],
      currency="EUR",
      name="Monthly EUR retainer",
    )

  class Rates:
    """The mocked fetchExchangeRate: records each call and answers `answer`."""

    def __init__(self) -> None:
      self.calls: list[tuple[Any, ...]] = []
      self.answer: dict[str, Any] | None = None

    async def __call__(self, currency: str, day: str | None = None, session: AsyncSession | None = None) -> Any:
      self.calls.append((currency, day, session))
      return self.answer

  @pytest.fixture
  def rates(self, monkeypatch: pytest.MonkeyPatch) -> "TestExecuteRecurringScheduleForeignCurrency.Rates":
    from api.currency import riksbanken

    fake = self.Rates()
    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fake)
    return fake

  async def test_fetches_the_rate_for_the_invoice_date_through_the_shared_cache_client(
    self, session: AsyncSession, company: UUID, user: User, rates: Rates
  ) -> None:
    # The cron used to fetch the rate with neither the date nor the database client, skipping the exchange_rates
    # cache and the Riksbanken-429 fallback build_invoice_write_data uses. The call shape must match it.
    rates.answer = {"currency": "EUR", "rate": 11.5, "date": "2026-07-04"}
    s = await self._schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY, suppress_auto_send=True)
    assert result.invoice_id
    assert rates.calls == [("EUR", "2026-07-06", session)]
    invoice = await invoice_of(session, result.invoice_id)
    assert (invoice["exchange_rate"], invoice["exchange_rate_date"]) == (Decimal("11.5"), date(2026, 7, 4))

  async def test_keeps_continue_on_null_a_missing_rate_never_fails_the_cron_run(self, session: AsyncSession, company: UUID, user: User, rates: Rates) -> None:
    s = await self._schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY, suppress_auto_send=True)
    assert result.invoice_id
    assert (await invoice_of(session, result.invoice_id))["exchange_rate"] is None


# ── executeRecurringSchedule dimension propagation ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestExecuteRecurringScheduleDimensions:
  async def _schedule(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    await seed_company(session, company, user)
    customer = await insert_customer(session, company, user.id, email="kund@test.se", customer_type="swedish_business", country="SE")
    return await make_schedule(
      session,
      company,
      user,
      customer,
      items=[{**CONSULTING, "dimensions": {"6": "P002"}}, {"description": "Resersättning", "quantity": 1, "unit": "st", "unit_price": 500, "vat_rate": 25}],
      default_dimensions={"1": "KS1", "6": "P001"},
      name="Monthly retainer",
    )

  async def test_copies_the_schedule_bag_onto_the_invoice_and_per_item_bags_onto_items(self, session: AsyncSession, company: UUID, user: User) -> None:
    s = await self._schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY, suppress_auto_send=True)
    assert len(await company_invoices(session, company)) == 1
    assert (await invoice_of(session, result.invoice_id))["default_dimensions"] == {"1": "KS1", "6": "P001"}
    items = await items_of(session, result.invoice_id)
    # An untagged template item lands as an explicit empty bag, matching the invoice_items column default.
    assert [i["dimensions"] for i in items] == [{"6": "P002"}, {}]

  async def test_a_legacy_schedule_row_without_the_columns_spawns_empty_bags(self, session: AsyncSession, company: UUID, user: User) -> None:
    s = await self._schedule(session, company, user)
    schedule = await load_schedule(session, s)
    del schedule["default_dimensions"]
    for item in schedule["items"]:
      item.pop("dimensions", None)
    result = await execute_recurring_schedule(session, schedule, TODAY, suppress_auto_send=True)
    assert (await invoice_of(session, result.invoice_id))["default_dimensions"] == {}
    assert [i["dimensions"] for i in await items_of(session, result.invoice_id)] == [{}, {}]


# ── a recording caller: onInvoiceCreated, and what a failure leaves behind ───────────────────────────────────────


@pytest_asyncio.fixture
async def durable(session: AsyncSession) -> AsyncIterator[AsyncSession]:
  """The run's own session: it shares the test's transaction, and commits and rolls back savepoints of it."""
  own = AsyncSession(bind=await session.connection(), expire_on_commit=False, join_transaction_mode="create_savepoint")
  yield own
  await own.close()


@pytest.fixture
def executed_events() -> Iterator[list[Any]]:
  seen: list[Any] = []

  async def on_executed(payload: Any, _session: Any = None) -> None:
    seen.append(payload)

  off = event_bus.on("recurring_invoice.executed", on_executed)
  yield seen
  off()


async def draft_schedule(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  await seed_company(session, company, user)
  customer = await insert_customer(session, company, user.id, email="kund@test.se", customer_type="swedish_business", country="SE")
  return await load_schedule(session, await make_schedule(session, company, user, customer, auto_send=True, name="Monthly retainer"))


async def recorded(_invoice_id: str) -> None:
  """A hook whose record landed."""


class ErrorLog:
  """The service's log: errors are what reaches the error tracker; every other level stays silent."""

  def __init__(self) -> None:
    self.errors: list[tuple[str, dict[str, Any]]] = []

  def bind(self, **_context: Any) -> "ErrorLog":
    return self

  def warning(self, *_args: Any, **_kwargs: Any) -> None: ...

  def error(self, message: str, **context: Any) -> None:
    self.errors.append((message, context))


def failing_emit(monkeypatch: pytest.MonkeyPatch) -> None:
  async def emit(*_args: Any, **_kwargs: Any) -> None:
    raise RuntimeError("bus down")

  monkeypatch.setattr(event_bus, "emit", emit)


def failing_delete(monkeypatch: pytest.MonkeyPatch) -> None:
  async def delete(*_args: Any) -> bool:
    raise RuntimeError("connection reset")

  monkeypatch.setattr(recurring_schedule_service, "_delete_unnumbered_draft", delete)


@pytest.mark.asyncio
class TestOnInvoiceCreated:
  """The caller records the invoice before the send."""

  async def test_is_called_once_the_invoice_and_its_lines_exist_with_the_invoice_id(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    calls: list[tuple[str, int, int]] = []

    async def hook(invoice_id: str) -> None:
      calls.append((invoice_id, len(await company_invoices(session, company)), len(await items_of(session, invoice_id))))

    result = await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=hook)
    assert calls == [(result.invoice_id, 1, 1)]

  async def test_not_landed_removes_the_unnumbered_draft_and_rethrows(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, executed_events: list[Any]
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    raised: list[RecurringRecordNotLandedError] = []

    async def hook(invoice_id: str) -> None:
      raised.append(RecurringRecordNotLandedError(invoice_id, "the fence gave the claim back"))
      raise raised[0]

    with pytest.raises(RecurringRecordNotLandedError) as failure:
      await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=hook)
    assert failure.value is raised[0]
    assert await company_invoices(session, company) == []
    # Nothing was sent or announced for an invoice that no longer exists.
    assert executed_events == []

  @pytest.mark.parametrize("change", ["invoice_number = 'F-77'", "status = 'cancelled'"])
  async def test_the_removal_only_ever_takes_an_unnumbered_draft(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, change: str
  ) -> None:
    schedule = await draft_schedule(session, company, user)

    async def hook(invoice_id: str) -> None:
      await session.execute(text(f"UPDATE invoices SET {change} WHERE id = :i"), {"i": UUID(invoice_id)})
      raise RecurringRecordNotLandedError(invoice_id, "schedule update failed")

    with pytest.raises(RecurringInvoiceKeptError):
      await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=hook)
    assert len(await company_invoices(session, company)) == 1

  async def test_not_landed_but_the_draft_not_confirmed_gone_is_thrown_as_kept(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Re-raising the hook's error would let the caller give the run back beside a draft that may still be there: the next
    # run bills the period again.
    schedule = await draft_schedule(session, company, user)
    failing_delete(monkeypatch)
    raised: list[RecurringRecordNotLandedError] = []

    async def hook(invoice_id: str) -> None:
      raised.append(RecurringRecordNotLandedError(invoice_id, "schedule update failed", datetime(2026, 7, 6, 6, 30, tzinfo=UTC)))
      raise raised[0]

    with pytest.raises(RecurringInvoiceKeptError) as failure:
      await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=hook)
    [invoice] = await company_invoices(session, company)
    assert (failure.value.invoice_id, failure.value.reason) == (str(invoice["id"]), raised[0])

  async def test_any_other_error_keeps_the_draft_and_is_thrown_as_kept_the_record_may_have_landed(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, executed_events: list[Any]
  ) -> None:
    schedule = await draft_schedule(session, company, user)

    async def hook(invoice_id: str) -> None:
      raise RuntimeError(f"the record of invoice {invoice_id} on the schedule is not confirmed: connection reset")

    # Removing it could leave a schedule moved on with no invoice for the period.
    with pytest.raises(RecurringInvoiceKeptError) as failure:
      await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=hook)
    [invoice] = await company_invoices(session, company)
    assert failure.value.invoice_id == str(invoice["id"])
    assert executed_events == []

  async def test_a_failure_after_the_record_is_thrown_as_kept_the_caller_must_not_retry_the_run(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    failing_emit(monkeypatch)
    with pytest.raises(RecurringInvoiceKeptError) as failure:
      await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=recorded)
    [invoice] = await company_invoices(session, company)
    assert failure.value.invoice_id == str(invoice["id"])

  async def test_without_the_hook_a_late_failure_is_thrown_as_it_is(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    failing_emit(monkeypatch)
    with pytest.raises(RuntimeError, match="^bus down$"):
      await execute_recurring_schedule(session, schedule, TODAY, suppress_auto_send=True)


class Header:
  """The header INSERT: the ids it was sent under, `lost` (an error answered instead of being sent), `answer_lost` (sent
  and committed, its answer lost), `replayed` (sent twice), and the read-backs with `read_failure`."""

  def __init__(self) -> None:
    self.ids: list[str] = []
    self.lost: Exception | None = None
    self.answer_lost = False
    self.replayed = False
    self.read_backs: list[tuple[str, str]] = []
    self.read_failure = False


@pytest.fixture
def header(monkeypatch: pytest.MonkeyPatch) -> Header:
  spy = Header()
  real_insert = recurring_schedule_service._insert_header
  real_returning = recurring_schedule_service.insert_returning
  real_read_back = recurring_schedule_service._read_back_header

  async def insert_returning(session: AsyncSession, table: str, values: dict[str, Any]) -> Any:
    spy.ids.append(values["id"])
    if spy.lost is not None:
      raise spy.lost
    return await real_returning(session, table, values)

  async def insert_header(session: AsyncSession, durable: bool, values: dict[str, Any]) -> None:
    await real_insert(session, durable, values)
    if spy.replayed:
      await real_insert(session, durable, values)
    if spy.answer_lost:
      raise ConnectionResetError(LOST)

  async def read_back(session: AsyncSession, invoice_id: str, company_id: str) -> bool:
    spy.read_backs.append((invoice_id, company_id))
    if spy.read_failure:
      raise ConnectionRefusedError("connection refused")
    return await real_read_back(session, invoice_id, company_id)

  monkeypatch.setattr(recurring_schedule_service, "insert_returning", insert_returning)
  monkeypatch.setattr(recurring_schedule_service, "_insert_header", insert_header)
  monkeypatch.setattr(recurring_schedule_service, "_read_back_header", read_back)
  return spy


LOST = "upstream connect error or disconnect/reset before headers"


@pytest.mark.asyncio
class TestTheHeaderIsInsertedUnderAnIdTheRunGenerates:
  """accounted#211: an INSERT that answers an error may have landed, and the run's own id settles it."""

  async def _fail(self, session: AsyncSession, schedule: dict[str, Any], hook: Any = recorded) -> Exception:
    with pytest.raises(Exception) as failure:
      await execute_recurring_schedule(session, schedule, TODAY, suppress_auto_send=True, on_invoice_created=hook)
    return failure.value

  async def test_the_insert_carries_an_id_generated_for_this_run_a_fresh_one_each_run(
    self, session: AsyncSession, company: UUID, user: User, header: Header
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    results = [await execute_recurring_schedule(session, schedule, TODAY, suppress_auto_send=True) for _ in range(2)]
    assert [UUID(i).version for i in header.ids] == [4, 4]
    assert header.ids == [result.invoice_id for result in results]
    assert header.ids[0] != header.ids[1]

  async def test_an_error_and_no_row_under_the_id_is_kept_for_a_caller_that_records(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, header: Header
  ) -> None:
    # The run holds the schedule instead of retrying beside it.
    schedule = await draft_schedule(session, company, user)
    header.lost = ConnectionResetError(LOST)
    hooked: list[str] = []

    async def hook(invoice_id: str) -> None:
      hooked.append(invoice_id)

    failure = await self._fail(durable, schedule, hook)
    assert isinstance(failure, RecurringInvoiceKeptError)
    assert failure.invoice_id == header.ids[0]
    assert str(failure) == f"failed to insert invoice from schedule: {LOST}"
    # Read back by the id the run gave it, in its company; nothing after the insert.
    assert header.read_backs == [(header.ids[0], str(company))]
    assert hooked == []
    assert await items_of(session, header.ids[0]) == []

  async def test_an_error_but_landed_the_read_back_finds_it_and_the_run_goes_on_with_it(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, header: Header
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    header.answer_lost = True
    hooked: list[str] = []

    async def hook(invoice_id: str) -> None:
      hooked.append(invoice_id)

    result = await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=hook)
    assert header.ids == [result.invoice_id] == hooked
    assert [str(i["id"]) for i in await company_invoices(session, company)] == [result.invoice_id]
    assert len(await items_of(session, result.invoice_id)) == 1

  @pytest.mark.parametrize(
    "refusal",
    [
      pytest.param("23514", id="a constraint"),
      pytest.param("40001", id="a serialization failure rolled back"),
      pytest.param("40002", id="a deferred constraint at commit"),
      pytest.param("40P01", id="a deadlock rolled back"),
      pytest.param("42501", id="an access refusal"),
      pytest.param("P0001", id="a trigger"),
      pytest.param(ConnectionRefusedError("refused"), id="could not connect"),
      pytest.param(PoolTimeoutError("refused"), id="no pool connection in time"),
    ],
  )
  async def test_a_refusal_by_the_database_itself_and_no_row_is_the_failure_as_it_is_even_for_a_caller_that_records(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, header: Header, refusal: str | Exception
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    if isinstance(refusal, str):
      await refuse_inserts(session, "invoices", "refused", refusal)
    else:
      header.lost = refusal
    failure = await self._fail(durable, schedule)
    # Given back by the caller, so the next run retries.
    assert not isinstance(failure, RecurringInvoiceKeptError)
    assert str(failure) == "failed to insert invoice from schedule: refused"
    # Read back first, whatever the code.
    assert len(header.read_backs) == 1

  @pytest.mark.parametrize(
    "answer",
    [
      pytest.param(ConnectionResetError("unsure"), id="the connection lost mid-command, at COMMIT included"),
      pytest.param("40003", id="statement completion unknown"),
      pytest.param("57014", id="a statement timeout"),
      pytest.param("08006", id="a connection failure"),
    ],
  )
  async def test_an_answer_that_does_not_prove_nothing_landed_and_no_row_yet_is_kept(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, header: Header, answer: str | Exception
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    if isinstance(answer, str):
      await refuse_inserts(session, "invoices", "unsure", answer)
    else:
      header.lost = answer
    failure = await self._fail(durable, schedule)
    assert isinstance(failure, RecurringInvoiceKeptError)
    assert failure.invoice_id == header.ids[0]

  async def test_a_replayed_insert_answered_23505_on_its_own_key_goes_on_with_the_row(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, header: Header
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    header.replayed = True
    hooked: list[str] = []

    async def hook(invoice_id: str) -> None:
      hooked.append(invoice_id)

    result = await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=hook)
    assert header.ids == [result.invoice_id, result.invoice_id]
    assert len(header.read_backs) == 1
    assert hooked == [result.invoice_id]
    assert len(await items_of(session, result.invoice_id)) == 1

  async def test_a_refusal_code_with_a_read_back_that_fails_is_kept(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, header: Header
  ) -> None:
    # The code alone does not prove the row absent.
    schedule = await draft_schedule(session, company, user)
    await refuse_inserts(session, "invoices", "duplicate key", "23505")
    header.read_failure = True
    assert isinstance(await self._fail(durable, schedule), RecurringInvoiceKeptError)

  async def test_without_a_caller_that_records_the_failure_as_it_is(self, session: AsyncSession, company: UUID, user: User, header: Header) -> None:
    schedule = await draft_schedule(session, company, user)
    header.lost = ConnectionResetError(LOST)
    failure = await self._fail(session, schedule, None)
    assert not isinstance(failure, RecurringInvoiceKeptError)
    assert str(failure) == f"failed to insert invoice from schedule: {LOST}"


@pytest.mark.asyncio
class TestADraftTheRunCannotUseIsRemovedNeverLeftBesideTheNextOne:
  async def test_a_failed_reload_removes_the_draft_before_throwing(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, header: Header, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The retry after the released claim creates the only one.
    schedule = await draft_schedule(session, company, user)
    refuse_reads(monkeypatch, "FROM invoices i")
    hooked: list[str] = []

    async def hook(invoice_id: str) -> None:
      hooked.append(invoice_id)

    with pytest.raises(RuntimeError, match="^failed to reload created invoice$"):
      await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=hook)
    assert len(header.ids) == 1
    assert await company_invoices(session, company) == []
    assert hooked == []

  async def test_with_a_caller_that_records_a_draft_whose_removal_is_not_confirmed_is_thrown_as_kept(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    refuse_reads(monkeypatch, "FROM invoices i")
    failing_delete(monkeypatch)
    with pytest.raises(RecurringInvoiceKeptError, match="^failed to reload created invoice$") as failure:
      await execute_recurring_schedule(durable, schedule, TODAY, suppress_auto_send=True, on_invoice_created=recorded)
    [invoice] = await company_invoices(session, company)
    assert failure.value.invoice_id == str(invoice["id"])

  @pytest.mark.parametrize("records", [True, False])
  async def test_the_same_for_lines_that_could_not_be_inserted(
    self, session: AsyncSession, durable: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, records: bool
  ) -> None:
    # Kept for a caller that records, as it is for any other.
    schedule = await draft_schedule(session, company, user)
    await refuse_inserts(session, "invoice_items", "items down", "P0001")
    failing_delete(monkeypatch)
    with pytest.raises(Exception, match="^failed to insert invoice items: items down$") as failure:
      await execute_recurring_schedule(
        durable if records else session, schedule, TODAY, suppress_auto_send=True, on_invoice_created=recorded if records else None
      )
    assert isinstance(failure.value, RecurringInvoiceKeptError) is records

  async def test_a_removal_that_deletes_nothing_is_reported_as_an_error_with_the_original_failure_still_thrown(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    schedule = await draft_schedule(session, company, user)
    refuse_reads(monkeypatch, "FROM invoices i")
    log = ErrorLog()
    monkeypatch.setattr(recurring_schedule_service, "_log", log)

    async def nothing(*_args: Any) -> bool:
      return False

    monkeypatch.setattr(recurring_schedule_service, "_delete_unnumbered_draft", nothing)
    with pytest.raises(RuntimeError, match="^failed to reload created invoice$"):
      await execute_recurring_schedule(session, schedule, TODAY, suppress_auto_send=True)
    [invoice] = await company_invoices(session, company)
    [(message, context)] = log.errors
    assert "recurring draft could not be removed" in message
    assert context["error"]
    assert context["invoiceId"] == str(invoice["id"])


# ── executeRecurringSchedule VAT registration gate (issue #1719) ─────────────────────────────────────────────────


@pytest.mark.asyncio
class TestExecuteRecurringScheduleVatRegistrationGate:
  ITEMS = [
    # The dialog's default for a new template line.
    CONSULTING,
    # null = inherit the customer default at spawn time (25 % for a Swedish customer), the other leg of the bug.
    {"description": "Serviceavgift", "quantity": 1, "unit": "st", "unit_price": 500, "vat_rate": None},
  ]

  async def _schedule(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    customer = await insert_customer(session, company, user.id, customer_type="swedish_business", country="SE")
    return await make_schedule(session, company, user, customer, items=self.ITEMS, name="Monthly retainer")

  async def test_spawns_a_momsfri_invoice_when_the_company_is_not_vat_registered(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The reported bug: momskrysset (company_settings.vat_registered) is off, yet the cron-spawned invoice carried 25 %
    # moms, from the stored template rate and from the customer-default fallback for null-rate lines.
    await seed_company(session, company, user, vat_registered=False, vat_number=None)
    s = await self._schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY, suppress_auto_send=True)
    assert len(await company_invoices(session, company)) == 1
    invoice = await invoice_of(session, result.invoice_id)
    assert {k: invoice[k] for k in ("subtotal", "vat_amount", "total", "vat_treatment", "vat_rate", "moms_ruta", "reverse_charge_text")} == {
      "subtotal": Decimal(10500),
      "vat_amount": Decimal(0),
      "total": Decimal(10500),
      "vat_treatment": "exempt",
      "vat_rate": Decimal(0),
      "moms_ruta": None,
      "reverse_charge_text": None,
    }
    items = await items_of(session, result.invoice_id)
    assert len(items) == 2
    assert [(i["vat_rate"], i["vat_amount"]) for i in items] == [(Decimal(0), Decimal(0))] * 2

  async def test_keeps_vat_for_a_registered_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    await seed_company(session, company, user, vat_registered=True)
    s = await self._schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY, suppress_auto_send=True)
    invoice = await invoice_of(session, result.invoice_id)
    assert {k: invoice[k] for k in ("subtotal", "vat_amount", "total", "vat_treatment", "vat_rate", "moms_ruta")} == {
      "subtotal": Decimal(10500),
      "vat_amount": Decimal(2625),
      "total": Decimal(13125),
      "vat_treatment": "standard_25",
      "vat_rate": Decimal(25),
      "moms_ruta": "05",
    }

  async def test_treats_a_missing_company_settings_row_as_registered_no_behavior_change(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Without a settings row the real F-series has no counter; the TS mocked ensureInvoiceNumber, so does this case.
    async def numbered(_session: AsyncSession, _company_id: Any, invoice: dict[str, Any]) -> str:
      invoice["invoice_number"] = "F-1"
      return "F-1"

    monkeypatch.setattr(recurring_schedule_service, "ensure_invoice_number", numbered)
    s = await self._schedule(session, company, user)
    result = await execute_recurring_schedule(session, await load_schedule(session, s), TODAY, suppress_auto_send=True)
    invoice = await invoice_of(session, result.invoice_id)
    assert (invoice["vat_amount"], invoice["vat_treatment"]) == (Decimal(2625), "standard_25")


# ── executeRecurringSchedule text rows and placeholders ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestExecuteRecurringScheduleTextRowsAndPlaceholders:
  today = datetime(2026, 10, 5, 6, 30, tzinfo=UTC)
  TEXT = {"line_type": "text", "quantity": 0, "unit": "", "unit_price": 0, "vat_rate": None}

  async def _schedule(self, session: AsyncSession, company: UUID, user: User, items: list[dict[str, Any]]) -> UUID:
    await seed_company(session, company, user)
    customer = await insert_customer(session, company, user.id, language="sv", customer_type="swedish_business", country="SE")
    return await make_schedule(
      session,
      company,
      user,
      customer,
      items=items,
      name="Retainer",
      day_of_month=5,
      interval_months=1,
      notes="Fakturan avser {månad} {år}. Period {periodstart} - {periodslut}.",
      period_start=date(2026, 10, 1),
      next_run_date=date(2026, 10, 5),
    )

  async def test_substitutes_placeholders_in_notes_and_descriptions_copies_text_rows_and_bills_only_product_rows(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(
      session,
      company,
      user,
      [
        {**self.TEXT, "description": "Arbete utfört i {föregående månad}"},
        {"line_type": "product", "description": "Konsulttimmar {månad}", "quantity": 10, "unit": "tim", "unit_price": 1000, "vat_rate": 25},
        {**self.TEXT, "description": ""},
      ],
    )
    result = await execute_recurring_schedule(session, await load_schedule(session, s), self.today)
    assert result.invoice_id
    header = await invoice_of(session, result.invoice_id)
    assert header["notes"] == "Fakturan avser oktober 2026. Period 2026-10-01 - 2026-10-31."
    # Totals come from the single product row only: 10 x 1000 + 25 % VAT.
    assert (header["subtotal"], header["vat_amount"], header["total"]) == (Decimal(10000), Decimal(2500), Decimal(12500))
    rows = await items_of(session, result.invoice_id)
    assert [(r["line_type"], r["description"]) for r in rows] == [
      ("text", "Arbete utfört i september"),
      ("product", "Konsulttimmar oktober"),
      ("text", ""),
    ]
    keys = ("quantity", "unit", "unit_price", "line_total", "vat_rate", "vat_amount")
    assert [rows[0][k] for k in keys] == [Decimal(0), "", Decimal(0), Decimal(0), Decimal(0), Decimal(0)]
    assert [rows[1][k] for k in keys] == [Decimal(10), "tim", Decimal(1000), Decimal(10000), Decimal(25), Decimal(2500)]

  async def test_refuses_a_schedule_whose_only_rows_are_text_rows(self, session: AsyncSession, company: UUID, user: User) -> None:
    s = await self._schedule(session, company, user, [{**self.TEXT, "description": "Bara text"}])
    with pytest.raises(RuntimeError, match="no billable items"):
      await execute_recurring_schedule(session, await load_schedule(session, s), self.today)
    assert await company_invoices(session, company) == []

  @pytest.mark.parametrize(
    ("run_at", "invoice_date", "due_date", "notes", "line"),
    [
      # Winter time: 23:30Z on 31 October is 00:30 on 1 November in Stockholm (a "Skapa faktura nu" click, or a schedule
      # sending at 00:00).
      pytest.param(
        datetime(2026, 10, 31, 23, 30, tzinfo=UTC),
        date(2026, 11, 1),
        date(2026, 12, 1),
        "Fakturan avser november 2026. Period 2026-10-01 - 2026-10-31.",
        "Konsulttimmar november",
        id="the Stockholm day of the run, not the UTC day (#58)",
      ),
      # 22:30Z on 31 August is 00:30 on 1 September in Stockholm (CEST).
      pytest.param(
        datetime(2026, 8, 31, 22, 30, tzinfo=UTC),
        date(2026, 9, 1),
        date(2026, 10, 1),
        "Fakturan avser september 2026.",
        "Konsulttimmar september",
        id="the Stockholm day in summer time too (#58)",
      ),
      # 21:30Z on 31 August is 23:30 the same day in Stockholm.
      pytest.param(
        datetime(2026, 8, 31, 21, 30, tzinfo=UTC),
        date(2026, 8, 31),
        date(2026, 9, 30),
        "Fakturan avser augusti 2026.",
        "Konsulttimmar augusti",
        id="the same day for a run late in the Swedish evening",
      ),
    ],
  )
  async def test_dates_the_invoice_on(
    self, session: AsyncSession, company: UUID, user: User, run_at: datetime, invoice_date: date, due_date: date, notes: str, line: str
  ) -> None:
    s = await self._schedule(session, company, user, [{**CONSULTING, "description": "Konsulttimmar {månad}"}])
    result = await execute_recurring_schedule(session, await load_schedule(session, s), run_at)
    header = await invoice_of(session, result.invoice_id)
    assert (header["invoice_date"], header["due_date"]) == (invoice_date, due_date)
    assert header["notes"].startswith(notes)
    assert [i["description"] for i in await items_of(session, result.invoice_id)] == [line]


# ── executeRecurringSchedule article links (accounted#52) ────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestExecuteRecurringScheduleArticleLinks:
  LINE: dict[str, Any] = {"description": "Hosting", "quantity": 1, "unit": "st", "unit_price": 1000, "vat_rate": None}

  async def _article(self, session: AsyncSession, company: UUID, user_id: UUID, **columns: Any) -> UUID:
    values = {"id": uuid4(), "company_id": company, "user_id": user_id, "name": "Hosting", **columns}
    await session.execute(text(f"INSERT INTO articles ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
    return values["id"]

  async def _account(self, session: AsyncSession, company: UUID, user: User, number: str, *, active: bool = True) -> None:
    kind = {"2": ("liability", "credit"), "3": ("revenue", "credit")}[number[0]]
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, is_active)
        VALUES (:u, :c, :n, 'Konto', :class, :group, :type, :normal, :active)
        ON CONFLICT (company_id, account_number) DO UPDATE SET is_active = EXCLUDED.is_active
      """),
      {"u": user.id, "c": company, "n": number, "class": int(number[0]), "group": number[:2], "type": kind[0], "normal": kind[1], "active": active},
    )

  async def _schedule(
    self, session: AsyncSession, company: UUID, user: User, items: list[dict[str, Any]], customer_type: str = "swedish_business", country: str = "SE"
  ) -> dict[str, Any]:
    await seed_company(session, company, user)
    customer = await insert_customer(session, company, user.id, customer_type=customer_type, country=country)
    return await load_schedule(session, await make_schedule(session, company, user, customer, items=items))

  async def test_writes_the_article_its_number_and_revenue_account_and_its_rate_on_a_line_without_one(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    article = await self._article(session, company, user.id, article_number=" A-10 ", revenue_account="3041", vat_rate=12)
    await self._account(session, company, user, "3041")
    schedule = await self._schedule(session, company, user, [{**self.LINE, "article_id": article}, {**self.LINE, "description": "Fri rad"}])
    result = await execute_recurring_schedule(session, schedule, TODAY)
    linked, free = await items_of(session, result.invoice_id)
    keys = ("article_id", "article_number", "revenue_account", "vat_rate", "vat_amount")
    assert [linked[k] for k in keys] == [article, "A-10", "3041", 12, 120]
    assert [free[k] for k in keys] == [None, None, None, 25, 250]

  async def test_keeps_the_lines_own_rate_over_the_articles(self, session: AsyncSession, company: UUID, user: User) -> None:
    article = await self._article(session, company, user.id, vat_rate=12)
    schedule = await self._schedule(session, company, user, [{**self.LINE, "article_id": article, "vat_rate": 6}])
    [item] = await items_of(session, (await execute_recurring_schedule(session, schedule, TODAY)).invoice_id)
    assert (item["article_id"], item["vat_rate"], item["revenue_account"]) == (article, 6, None)

  async def test_does_not_adopt_the_articles_domestic_rate_for_an_export_customer(self, session: AsyncSession, company: UUID, user: User) -> None:
    article = await self._article(session, company, user.id, vat_rate=25)
    schedule = await self._schedule(session, company, user, [{**self.LINE, "article_id": article}], "non_eu_business", "GB")
    [item] = await items_of(session, (await execute_recurring_schedule(session, schedule, TODAY)).invoice_id)
    assert (item["article_id"], item["vat_rate"], item["vat_amount"]) == (article, 0, 0)

  async def test_books_by_vat_treatment_when_the_article_account_is_inactive_or_balance_sheet_on_a_vat_line(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    inactive = await self._article(session, company, user.id, revenue_account="3999", vat_rate=25)
    balance = await self._article(session, company, user.id, revenue_account="2420", vat_rate=25)
    await self._account(session, company, user, "3999", active=False)
    await self._account(session, company, user, "2420")
    schedule = await self._schedule(session, company, user, [{**self.LINE, "article_id": inactive}, {**self.LINE, "article_id": balance}])
    items = await items_of(session, (await execute_recurring_schedule(session, schedule, TODAY)).invoice_id)
    assert [(i["article_id"], i["revenue_account"], i["vat_rate"]) for i in items] == [(inactive, None, 25), (balance, None, 25)]

  async def test_leaves_a_line_unlinked_when_the_article_is_not_this_companys(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await seed_other_company(session)
    foreign = await self._article(session, other.company_id, other.user_id, article_number="X-1", revenue_account="3041", vat_rate=12)
    schedule = await self._schedule(session, company, user, [self.LINE])
    schedule["items"][0]["article_id"] = str(foreign)
    [item] = await items_of(session, (await execute_recurring_schedule(session, schedule, TODAY)).invoice_id)
    assert (item["article_id"], item["article_number"], item["revenue_account"], item["vat_rate"]) == (None, None, None, 25)

  async def test_creates_nothing_when_the_article_read_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    schedule = await self._schedule(session, company, user, [self.LINE])
    schedule["items"][0]["article_id"] = "not-a-uuid"
    with pytest.raises(RuntimeError, match="article read failed"):
      await execute_recurring_schedule(session, schedule, TODAY)
    assert await company_invoices(session, company) == []
