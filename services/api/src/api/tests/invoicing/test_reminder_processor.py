"""Ports of src/lib/invoices/__tests__/reminder-processor.test.ts (21), reminder-processor-fee-booking.test.ts (4) and
reminder-processor-payment-gate.test.ts (2).

The TS ran processOverdueReminders against a Supabase proxy that recorded the query chain (`.is('credited_invoice_id',
null)`, the status allowlist, `.eq('document_type', 'invoice')`) and answered queued rows. Here the job reads real
invoice rows through the test session, so each asserted filter is a case with a row the filter must leave out next to
one it must keep. The mail service is the recording fake, the brand lookup is the TS's mock, the clock is pinned, and
createReminderFeeEntry runs for real (recorded) unless a case makes it fail as the TS mock did.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import reminder_fee_entries
from api.invoices import reminder_processor
from api.invoices.reminder_processor import ReminderSurcharges, calculate_days_overdue, determine_reminder_level, process_overdue_reminders, send_reminder
from api.mailer import brand_sender
from api.mailer.brand_sender import BrandSender
from api.mailer.reminder_templates import get_reminder_days_config
from api.models.user import User
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.conftest import FakeEmailService, insert_customer, insert_invoice, upsert_settings
from api.tests.ledger.conftest import insert_period
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 7, 6, 8, 0, tzinfo=UTC)
TODAY = NOW.date()


class Brand:
  """Stands in for the resolved brand: get_base_url_for_brand is the TS's mock here."""

  def __init__(self, app_name: str, domain: str) -> None:
    self.app_name = app_name
    self.domain = domain


class BrandLookup:
  def __init__(self) -> None:
    self.sender = BrandSender(from_name=None, from_address=None, reply_to=None, brand=None)
    self.base_url = "https://app.gnubok.se"
    self.sender_calls: list[Any] = []
    self.base_url_calls: list[Any] = []


@pytest.fixture
def brand(monkeypatch: pytest.MonkeyPatch) -> BrandLookup:
  lookup = BrandLookup()

  async def get_sender_for_company(company_id: Any) -> BrandSender:
    lookup.sender_calls.append(company_id)
    return lookup.sender

  def get_base_url_for_brand(b: Any) -> str:
    lookup.base_url_calls.append(b)
    return lookup.base_url

  monkeypatch.setattr(brand_sender, "get_sender_for_company", get_sender_for_company)
  monkeypatch.setattr(brand_sender, "get_base_url_for_brand", get_base_url_for_brand)
  return lookup


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(reminder_processor, "now_utc", lambda: NOW)


class FeeRecorder:
  """createReminderFeeEntry: records each input and books for real, or raises / answers None as the TS mock did."""

  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.error: Exception | None = None
    self.skip = False

  async def __call__(self, session: AsyncSession, input_: Any) -> Any:
    self.calls.append(dict(input_))
    if self.error is not None:
      raise self.error
    if self.skip:
      return None
    return await self.real(session, input_)

  real = staticmethod(reminder_fee_entries.create_reminder_fee_entry)


@pytest.fixture
def job(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, email_service: FakeEmailService, brand: BrandLookup) -> FeeRecorder:
  """The job's sessions are the test session (each commit a no-op)."""

  @asynccontextmanager
  async def session_maker() -> AsyncIterator[AsyncSession]:
    yield session

  async def no_op(*_args: Any, **_kwargs: Any) -> None:
    return None

  monkeypatch.setattr(reminder_processor, "AsyncSessionMaker", session_maker)
  monkeypatch.setattr(reminder_processor, "set_session_context", no_op)
  monkeypatch.setattr(session, "commit", no_op)
  recorder = FeeRecorder()
  monkeypatch.setattr(reminder_fee_entries, "create_reminder_fee_entry", recorder)
  return recorder


async def overdue_invoice(session: AsyncSession, company: UUID, user: User, *, days: int = 20, email: str | None = "kund@example.se", **columns: Any) -> UUID:
  """A sent SEK faktura `days` past due with a customer who has an email."""
  customer = await insert_customer(session, company, user.id, email=email)
  values: dict[str, Any] = {
    "status": "sent",
    "invoice_number": f"F{uuid4().hex[:7]}",
    "due_date": TODAY - timedelta(days=days),
    "invoice_date": TODAY - timedelta(days=days + 30),
    "customer_id": customer,
    **columns,
  }
  return await insert_invoice(session, company, user.id, **values)


async def settings(session: AsyncSession, company: UUID, user: User, **values: Any) -> None:
  await upsert_settings(session, company, user.id, **{"bankgiro": "123-4567", "company_name": "Kund AB", **values})


def reminded(result: dict[str, Any]) -> set[str]:
  return {str(r["invoiceId"]) for r in result["results"]}


async def reminder_rows(session: AsyncSession, invoice_id: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM invoice_reminders WHERE invoice_id = :i"), {"i": invoice_id})).mappings().all()]


async def fee_entries(session: AsyncSession, company: UUID) -> int:
  return (
    await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'reminder_fee'"), {"c": company})
  ).scalar_one()


# ── reminder-processor.test.ts ──────────────────────────────────────────────────────────────────────────────────


class TestDetermineReminderLevel:
  def test_returns_none_below_the_level_1_threshold(self) -> None:
    assert determine_reminder_level(10, []) is None

  def test_returns_1_at_15_days_overdue(self) -> None:
    assert determine_reminder_level(15, []) == 1

  def test_returns_2_at_30_days_when_level_1_already_sent(self) -> None:
    assert determine_reminder_level(30, [1]) == 2

  def test_returns_3_at_45_days_when_1_and_2_already_sent(self) -> None:
    assert determine_reminder_level(45, [1, 2]) == 3

  def test_returns_none_when_all_levels_have_been_sent(self) -> None:
    assert determine_reminder_level(60, [1, 2, 3]) is None

  def test_uses_a_company_specific_schedule(self) -> None:
    config = {1: 7, 2: 21, 3: 35}
    assert determine_reminder_level(6, [], config) is None
    assert determine_reminder_level(7, [], config) == 1
    assert determine_reminder_level(21, [1], config) == 2
    assert determine_reminder_level(35, [1, 2], config) == 3


class TestGetReminderDaysConfig:
  def test_returns_the_existing_defaults_when_no_company_settings_are_supplied(self) -> None:
    assert get_reminder_days_config() == {1: 15, 2: 30, 3: 45}

  def test_returns_configured_company_thresholds(self) -> None:
    assert get_reminder_days_config({"reminder_days_level_1": 5, "reminder_days_level_2": 10, "reminder_days_level_3": 20}) == {1: 5, 2: 10, 3: 20}

  def test_falls_back_to_defaults_for_an_invalid_stored_schedule(self) -> None:
    assert get_reminder_days_config({"reminder_days_level_1": 30, "reminder_days_level_2": 20, "reminder_days_level_3": 45}) == {1: 15, 2: 30, 3: 45}


class TestCalculateDaysOverdue:
  def test_returns_a_positive_number_for_a_past_due_date(self) -> None:
    days = calculate_days_overdue((TODAY - timedelta(days=10)).isoformat())
    assert 9 <= days <= 10


@pytest.mark.asyncio
class TestProcessOverdueRemindersCreditNoteFilter:
  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_excludes_credit_notes(self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder) -> None:
    # A credit note carries credited_invoice_id and a negative total: it must never trigger a payment reminder
    # (e.g. KR-F2026002).
    await settings(session, company, user)
    original = await overdue_invoice(session, company, user, status="credited")
    credit_note = await overdue_invoice(
      session, company, user, credited_invoice_id=original, subtotal=Decimal(-10000), vat_amount=Decimal(-2500), total=Decimal(-12500)
    )
    plain = await overdue_invoice(session, company, user)
    result = await process_overdue_reminders()
    assert reminded(result) == {str(plain)}
    assert await reminder_rows(session, credit_note) == []

  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_combines_the_credit_note_filter_with_status_allowlist_and_due_date_cutoff(
    self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder
  ) -> None:
    await settings(session, company, user, reminder_days_level_1=1, reminder_days_level_2=2, reminder_days_level_3=3)
    past_cutoff = await overdue_invoice(session, company, user, days=1)
    # Due today: not yet past the one-day cutoff, whatever the company's schedule.
    due_today = await overdue_invoice(session, company, user, days=0)
    draft = await overdue_invoice(session, company, user, status="draft")
    result = await process_overdue_reminders()
    assert reminded(result) == {str(past_cutoff)}
    assert await reminder_rows(session, due_today) == []
    assert await reminder_rows(session, draft) == []

  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_uses_a_positive_allowlist_so_paid_partially_paid_cancelled_credited_never_match(
    self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder
  ) -> None:
    await settings(session, company, user)
    terminal = [await overdue_invoice(session, company, user, status=status) for status in ("paid", "partially_paid", "cancelled", "credited")]
    sent = await overdue_invoice(session, company, user)
    result = await process_overdue_reminders()
    assert reminded(result) == {str(sent)}
    for invoice_id in terminal:
      assert await reminder_rows(session, invoice_id) == []

  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_only_considers_fakturor(self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder) -> None:
    # Proformas, delivery notes and quotes never get a påminnelse, and are never flipped to overdue.
    await settings(session, company, user)
    others = [await overdue_invoice(session, company, user, document_type=kind) for kind in ("proforma", "delivery_note", "quote")]
    faktura = await overdue_invoice(session, company, user)
    result = await process_overdue_reminders()
    assert reminded(result) == {str(faktura)}
    statuses = (await session.execute(text("SELECT status FROM invoices WHERE id = ANY(:ids)"), {"ids": others})).scalars().all()
    assert set(statuses) == {"sent"}

  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_includes_overdue_in_the_allowlist_so_level_2_and_3_re_fire(self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder) -> None:
    await settings(session, company, user)
    invoice_id = await overdue_invoice(session, company, user, days=35, status="overdue")
    await session.execute(
      text("INSERT INTO invoice_reminders (invoice_id, user_id, company_id, reminder_level, email_to) VALUES (:i, :u, :c, 1, 'kund@example.se')"),
      {"i": invoice_id, "u": user.id, "c": company},
    )
    result = await process_overdue_reminders()
    assert [(str(r["invoiceId"]), r["reminderLevel"], r["success"]) for r in result["results"]] == [(str(invoice_id), 2, True)]


def brand_mail_invoice() -> dict[str, Any]:
  return {
    **make_invoice(company_id="company-1", invoice_number="F-1001", due_date="2026-06-01", total=1250, currency="SEK"),
    "customer": make_customer(name="Erik Andersson", email="erik@example.se"),
  }


# bankgiro satisfies the payment-account gate; without a usable SEK account send_reminder refuses before ever reaching
# the mail path.
BRAND_COMPANY = make_company_settings(company_name="Kund AB", email="faktura@kund.se", bankgiro="123-4567")
NO_SURCHARGES = ReminderSurcharges(interest_amount=0, interest_rate=0, interest_from_date="2026-06-02", interest_days=0, reminder_fee=0)


@pytest.mark.asyncio
class TestSendReminderBrandMail:
  async def test_unbranded_canonical_action_link_and_default_from_fields(self, email_service: FakeEmailService, brand: BrandLookup) -> None:
    await send_reminder(brand_mail_invoice(), BRAND_COMPANY, 1, "tok-1", NO_SURCHARGES)
    [options] = email_service.sent
    assert "https://app.gnubok.se/invoice-action/tok-1" in options.text
    assert (options.from_name, options.reply_to, options.from_address) == ("Kund AB", "faktura@kund.se", None)

  async def test_branded_action_link_on_the_brand_domain_mail_rides_the_verified_brand_sender(
    self, email_service: FakeEmailService, brand: BrandLookup
  ) -> None:
    siffra = Brand("Siffra", "app.siffra.se")
    brand.sender = BrandSender(from_name="Siffra", from_address="noreply@post.siffra.se", reply_to="support@siffra.se", brand=siffra)  # type: ignore[arg-type]
    brand.base_url = "https://app.siffra.se"
    await send_reminder(brand_mail_invoice(), BRAND_COMPANY, 1, "tok-1", NO_SURCHARGES)
    assert brand.sender_calls == ["company-1"]
    assert brand.base_url_calls == [siffra]
    [options] = email_service.sent
    assert "https://app.siffra.se/invoice-action/tok-1" in options.text
    # The COMPANY stays the displayed sender; only the address is the brand's.
    assert (options.from_name, options.from_address, options.reply_to) == ("Kund AB", "noreply@post.siffra.se", "faktura@kund.se")
    assert "accounted" not in options.html.lower()

  async def test_unverified_brand_sender_domain_brand_link_but_no_from_address_override(self, email_service: FakeEmailService, brand: BrandLookup) -> None:
    brand.sender = BrandSender(from_name="Siffra", from_address=None, reply_to="support@siffra.se", brand=Brand("Siffra", "app.siffra.se"))  # type: ignore[arg-type]
    brand.base_url = "https://app.siffra.se"
    await send_reminder(brand_mail_invoice(), BRAND_COMPANY, 1, "tok-1", NO_SURCHARGES)
    [options] = email_service.sent
    assert "https://app.siffra.se/invoice-action/tok-1" in options.text
    assert options.from_address is None


GATE_SURCHARGES = ReminderSurcharges(interest_amount=0, interest_rate=0.1, interest_from_date=None, interest_days=0, reminder_fee=60)


def gate_invoice(currency: str) -> dict[str, Any]:
  return {**make_invoice(currency=currency, total=500), "customer": make_customer(email="kund@example.se")}


@pytest.mark.asyncio
class TestSendReminderPaymentAccountGate:
  async def test_skips_a_eur_reminder_when_the_company_has_no_eur_payment_account(self, email_service: FakeEmailService, brand: BrandLookup) -> None:
    sek_only = make_company_settings(bankgiro="123-4567", iban="SE4550000000058398257466")
    result = await send_reminder(gate_invoice("EUR"), sek_only, 1, "tok", GATE_SURCHARGES)
    assert result == {"success": False, "error": "INVOICE_PAYMENT_ACCOUNT_MISSING:EUR"}
    assert email_service.sent == []

  async def test_sends_a_sek_reminder_on_legacy_sek_details(self, email_service: FakeEmailService, brand: BrandLookup) -> None:
    result = await send_reminder(gate_invoice("SEK"), make_company_settings(bankgiro="123-4567"), 1, "tok", GATE_SURCHARGES)
    assert result["success"] is True

  async def test_sends_a_eur_reminder_once_a_eur_account_is_configured(self, email_service: FakeEmailService, brand: BrandLookup) -> None:
    company = make_company_settings(invoice_payment_accounts={"EUR": {"iban": "DE89370400440532013000", "bic": "DEUTDEFF"}})
    result = await send_reminder(gate_invoice("EUR"), company, 1, "tok", GATE_SURCHARGES)
    assert result["success"] is True


# ── reminder-processor-fee-booking.test.ts ──────────────────────────────────────────────────────────────────────


async def fee_world(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  """A SEK faktura 20 days overdue, fee enabled at 60 kr, an open 2026 period to book it in."""
  await settings(session, company, user, reminder_fee_enabled=True, reminder_fee_amount=60)
  await insert_period(session, company, user.id)
  return await overdue_invoice(session, company, user, total=Decimal(1000), subtotal=Decimal(800), vat_amount=Decimal(200), **columns)


@pytest.mark.asyncio
class TestFeeChargedOnlyWhenBooked:
  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_books_the_fee_with_a_tagged_invoices_dimensions_and_charges_it(
    self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder, email_service: FakeEmailService, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The fee booking itself (its dimension legs) is reminder-fee-entries' suite; here the input is what counts, so the
    # booking answers a posted verifikat as the TS mock did.
    invoice_id = await fee_world(session, company, user, default_dimensions=json.dumps({"6": "P001"}))
    entry = await _posted_fee_entry(session, company, user)
    calls: list[dict[str, Any]] = []

    async def booked(_session: AsyncSession, input_: Any) -> Any:
      calls.append(dict(input_))
      return {"journal_entry_id": str(entry)}

    monkeypatch.setattr(reminder_fee_entries, "create_reminder_fee_entry", booked)
    result = await process_overdue_reminders()
    assert result["sent"] == 1
    [call] = calls
    assert (call["invoiceId"], call["feeAmount"], call["invoiceDefaultDimensions"]) == (str(invoice_id), 60, {"6": "P001"})
    [row] = await reminder_rows(session, invoice_id)
    assert (row["reminder_fee"], row["fee_journal_entry_id"]) == (Decimal(60), entry)
    assert "Påminnelseavgift: " in email_service.sent[0].text

  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_books_an_untagged_invoices_fee_without_dimensions(self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder) -> None:
    invoice_id = await fee_world(session, company, user)
    await process_overdue_reminders()
    [call] = job.calls
    # The column is NOT NULL DEFAULT '{}': an untagged invoice hands over the empty bag (the TS fixture had none).
    assert call["invoiceDefaultDimensions"] == {}
    [row] = await reminder_rows(session, invoice_id)
    assert row["reminder_fee"] == Decimal(60)
    lines = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount, dimensions FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY account_number"),
        {"e": row["fee_journal_entry_id"]},
      )
    ).all()
    assert [(a, float(d), float(c)) for a, d, c, _ in lines] == [("1510", 60, 0), ("3990", 0, 60)]
    assert all(not dims for *_, dims in lines)

  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_sends_the_reminder_without_the_fee_when_the_fee_booking_fails(
    self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder, email_service: FakeEmailService
  ) -> None:
    invoice_id = await fee_world(session, company, user)
    job.error = RuntimeError("Konto 3990 kräver Projekt: välj ett värde innan bokföring.")
    result = await process_overdue_reminders()
    # The reminder still goes out, but no fee is claimed without a verifikat: not in the email, not on the row the
    # action page reads.
    assert result["sent"] == 1
    assert len(email_service.sent) == 1
    assert "Påminnelseavgift: " not in email_service.sent[0].text
    [row] = await reminder_rows(session, invoice_id)
    assert (row["reminder_fee"], row["fee_journal_entry_id"]) == (Decimal(0), None)

  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_sends_the_reminder_without_the_fee_when_no_open_fiscal_period_took_the_booking(
    self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder, email_service: FakeEmailService
  ) -> None:
    await settings(session, company, user, reminder_fee_enabled=True, reminder_fee_amount=60)
    invoice_id = await overdue_invoice(session, company, user)  # no fiscal period: the real booking answers None
    await process_overdue_reminders()
    assert len(job.calls) == 1
    assert len(email_service.sent) == 1
    assert "Påminnelseavgift: " not in email_service.sent[0].text
    [row] = await reminder_rows(session, invoice_id)
    assert (row["reminder_fee"], row["fee_journal_entry_id"]) == (Decimal(0), None)
    assert await fee_entries(session, company) == 0


async def _posted_fee_entry(session: AsyncSession, company: UUID, user: User) -> UUID:
  from api.tests.ledger.conftest import insert_entry

  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar_one()
  entry, _ = await insert_entry(session, company, user.id, period, [("1510", 60, 0), ("3990", 0, 60)], entry_date=date(2026, 7, 6), voucher_series="Z")
  return entry


# ── reminder-processor-payment-gate.test.ts ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestPaymentAccountGateBeforeWrites:
  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_books_nothing_and_inserts_nothing_when_the_company_has_no_account_for_the_invoice_currency(
    self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder, email_service: FakeEmailService
  ) -> None:
    await settings(session, company, user, iban="SE4550000000058398257466", reminder_fee_enabled=True, reminder_fee_amount=60)
    await insert_period(session, company, user.id)
    invoice_id = await overdue_invoice(session, company, user, currency="EUR", exchange_rate=Decimal("11.5"), invoice_number="F2026099")
    result = await process_overdue_reminders()
    assert (result["processed"], result["failed"]) == (1, 1)
    [r] = result["results"]
    assert (r["invoiceId"], r["reminderLevel"], r["success"], r["error"]) == (str(invoice_id), 1, False, "INVOICE_PAYMENT_ACCOUNT_MISSING:EUR")
    assert job.calls == []
    assert await fee_entries(session, company) == 0
    assert await reminder_rows(session, invoice_id) == []
    assert email_service.sent == []

  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_books_the_fee_inserts_the_row_and_sends_once_a_eur_account_is_configured(
    self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder, email_service: FakeEmailService
  ) -> None:

    await settings(
      session,
      company,
      user,
      bankgiro=None,
      reminder_fee_enabled=True,
      reminder_fee_amount=60,
      invoice_payment_accounts=json.dumps({"EUR": {"iban": "DE89370400440532013000", "bic": "DEUTDEFF"}}),
    )
    await insert_period(session, company, user.id)
    invoice_id = await overdue_invoice(session, company, user, currency="EUR", exchange_rate=Decimal("11.5"))
    result = await process_overdue_reminders()
    assert result["sent"] == 1
    assert len(job.calls) == 1
    assert await fee_entries(session, company) == 1
    assert len(await reminder_rows(session, invoice_id)) == 1
    [options] = email_service.sent
    assert "DE89 3704 0044 0532 0130 00" in options.html
    assert "SE45 5000 0000 0583 9825 7466" not in options.html


@pytest.mark.asyncio
class TestCompanyContextAcrossCommits:
  @behind_pin("files", "src/lib/invoices/__tests__/reminder-processor.test.ts", "company_settings.send_invoice_reminders defaults to false at the pin")
  async def test_every_commit_is_followed_by_the_company_context_again(
    self, session: AsyncSession, company: UUID, user: User, job: FeeRecorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Port-only: the context is transaction-local. The reminder row commits before the mail, and the status update
    # after it must still run scoped to the invoice's company.
    events: list[Any] = []

    async def context(_session: AsyncSession, ctx: Any) -> None:
      events.append(("context", ctx.company_id))

    async def commit() -> None:
      events.append(("commit", None))

    monkeypatch.setattr(reminder_processor, "set_session_context", context)
    monkeypatch.setattr(session, "commit", commit)
    await settings(session, company, user)
    invoice_id = await overdue_invoice(session, company, user)
    result = await process_overdue_reminders()
    assert result["sent"] == 1
    assert (await session.execute(text("SELECT status FROM invoices WHERE id = :i"), {"i": invoice_id})).scalar() == "overdue"
    assert events[0] == ("context", company)
    commits = [i for i, (kind, _) in enumerate(events) if kind == "commit"]
    assert len(commits) == 2
    assert all(events[i + 1] == ("context", company) for i in commits)
