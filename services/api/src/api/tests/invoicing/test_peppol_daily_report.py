"""Port of src/lib/invoices/__tests__/peppol-daily-report.test.ts (9 cases): the report over real deliveries, access rows
and grants. The TS queued the answers per table; the rendered mail is also compared with Node's over seeded reports in
tests/parity/invoicing/test_parity_peppol_daily_report.py."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices import peppol_daily_report
from api.invoices.peppol_daily_report import (
  QVALIA_DASHBOARD_URL,
  MonthSends,
  NewRequest,
  PeppolDailyReport,
  PeppolDailyReportNotSent,
  PeppolDailyReportSent,
  ReportDelivery,
  build_peppol_daily_report,
  get_peppol_daily_report_recipients,
  render_peppol_daily_report,
  send_peppol_daily_report,
)
from api.mailer.service import SendEmailResult
from api.models.user import User
from api.settings import settings
from api.tests.invoicing.conftest import FakeEmailService, insert_customer, insert_invoice, upsert_settings
from api.tests.invoicing.peppol_rows import ensure_fiscal_period, insert_delivery, insert_inbound
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 10, 19, 5, tzinfo=UTC)
SINCE = NOW - timedelta(days=1)
PLAN_RULE = "automatic: paid plan"


def oct_(day: int, hour: int, minute: int = 0) -> datetime:
  return datetime(2026, 10, day, hour, minute, tzinfo=UTC)


class Day:
  """The TS's mockSupabase(): company-1 .. company-10 by number, and the two deliveries of the day."""

  def __init__(self, session: AsyncSession, user: User) -> None:
    self.session = session
    self.user = user
    self.companies: dict[int, UUID] = {}
    self.sent: dict[str, Any] = {}
    self.failed: dict[str, Any] = {}

  def id(self, n: int) -> str:
    return str(self.companies[n])

  async def company(self, n: int, name: str | None) -> None:
    self.companies[n] = await make_company(self.session, self.user)
    await upsert_settings(self.session, self.companies[n], self.user.id, company_name=name)

  async def access(self, n: int, status: str, **columns: Any) -> None:
    values = {"status": status, "max_sends": None, "requested_at": None, "enabled_at": None, "enabled_by": None, "disabled_at": None, **columns}
    await self.session.execute(
      text(f"INSERT INTO peppol_access (company_id, {', '.join(values)}) VALUES (:c, {', '.join(f':{k}' for k in values)})"),
      {"c": self.companies[n], **values},
    )

  async def delivery(self, n: int, *, number: str, total: int, customer: str, **columns: Any) -> dict[str, Any]:
    company = self.companies[n]
    await ensure_fiscal_period(self.session, company, self.user.id)
    customer_id = await insert_customer(self.session, company, self.user.id, name=customer)
    invoice = await insert_invoice(self.session, company, self.user.id, status="sent", invoice_number=number, customer_id=customer_id, total=Decimal(total))
    return await insert_delivery(self.session, company, self.user.id, invoice_id=invoice, recipient_identifier="5560000001", **columns)

  async def seed(self) -> None:
    names = {1: "Säljare AB", 2: "Felande AB", 3: "Gräns AB", 5: "Ny Betalande AB", 6: "Ny Gratis AB", 8: "Påslagen AB", 10: "Pausad AB"}
    for n in range(1, 11):
      await self.company(n, names.get(n))
    sent_at = oct_(18, 9, 15)
    self.sent = await self.delivery(
      1, number="F-1042", total=12500, customer="Kund AB", provider_submission_id="qv-123", status_at=sent_at, submitted_at=sent_at
    )
    self.failed = await self.delivery(
      2,
      number="F-7",
      total=100,
      customer="Köpare AB",
      status="failed",
      status_at=oct_(18, 11),
      status_detail="Validation error: BR-CO-15",
      submitted_at=None,
      provider_submission_id=None,
    )
    # The month starts on 1 October in Stockholm: its first instant counts, the one before it does not.
    month_start = datetime(2026, 9, 30, 22, tzinfo=UTC)
    for submitted_at in (month_start, month_start - timedelta(seconds=1)):
      await self.delivery(1, number=f"F-{submitted_at.minute}", total=1, customer="Kund AB", status_at=submitted_at, submitted_at=submitted_at)
    # Never stamped, created this month; and one created before it.
    for created_at in (oct_(3, 8), month_start - timedelta(seconds=1)):
      await self.delivery(3, number=f"G-{created_at.day}", total=1, customer="Kund AB", status_at=oct_(3, 8), submitted_at=None, created_at=created_at)

    october = oct_(1, 8)
    for n, cap in ((1, 10), (3, 1), (4, 10)):
      await self.access(n, "enabled", max_sends=cap, enabled_at=october, enabled_by="anna")
    # Switched on by the plan rule last night; an older automatic one is not news.
    await self.access(8, "enabled", max_sends=10, requested_at=oct_(18, 18), enabled_at=oct_(18, 18), enabled_by=PLAN_RULE)
    await self.access(9, "enabled", max_sends=10, requested_at=oct_(2, 18), enabled_at=oct_(2, 18), enabled_by=PLAN_RULE)
    await self.access(5, "requested", requested_at=oct_(18, 20))
    await self.access(6, "requested", requested_at=oct_(18, 21))
    await self.access(7, "requested", requested_at=october)
    # Paused last night: the plan ended.
    await self.access(
      10, "requested", max_sends=10, requested_at=datetime(2026, 9, 1, 8, tzinfo=UTC), enabled_at=october, enabled_by="anna", disabled_at=oct_(19, 2)
    )
    # Who pays has one definition (peppol_plan_rule): company 5 pays, the rest do not (6 has the seeded trial).
    await self.session.execute(text("DELETE FROM capability_grants WHERE company_id = ANY(:c)"), {"c": [self.companies[5], self.companies[6]]})
    await self.session.execute(
      text("""
        INSERT INTO capability_grants (company_id, capability_key, source, expires_at)
        VALUES (:paying, 'email_send', 'manual', NULL), (:trial, 'email_send', 'trial', now() + interval '1 day')
      """),
      {"paying": self.companies[5], "trial": self.companies[6]},
    )
    for i, created_at in enumerate((oct_(18, 6), oct_(18, 7), oct_(17, 7))):
      await insert_inbound(self.session, {}, provider_document_id=f"doc-{i}", created_at=created_at.isoformat())


@pytest_asyncio.fixture
async def day(session: AsyncSession, user: User) -> Day:
  seeded = Day(session, user)
  await seeded.seed()
  return seeded


def quiet(**values: Any) -> PeppolDailyReport:
  return PeppolDailyReport(since=SINCE, until=NOW, **values)


class TestGetPeppolDailyReportRecipients:
  async def test_reads_a_comma_separated_list_and_drops_blanks(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PEPPOL_DAILY_REPORT_RECIPIENTS", " a@example.test, ,b@example.test,notanaddress ")
    assert get_peppol_daily_report_recipients() == ["a@example.test", "b@example.test"]
    monkeypatch.setattr(settings, "PEPPOL_DAILY_REPORT_RECIPIENTS", "")
    assert get_peppol_daily_report_recipients() == []


class TestBuildPeppolDailyReport:
  async def test_collects_the_day_the_month_per_company_what_the_plan_rule_did_and_the_new_requests_with_whether_they_pay(
    self, session: AsyncSession, day: Day
  ) -> None:
    report = await build_peppol_daily_report(session, NOW)

    assert report.since == SINCE
    assert report.sends == [
      ReportDelivery(
        id=str(day.sent["id"]),
        company_id=day.id(1),
        status="submission_accepted",
        status_at=oct_(18, 9, 15),
        status_detail=None,
        submitted_at=oct_(18, 9, 15),
        provider_submission_id="qv-123",
        recipient_scheme="0007",
        recipient_identifier="5560000001",
        invoice_number="F-1042",
        invoice_total=Decimal(12500),
        invoice_currency="SEK",
        customer_name="Kund AB",
      )
    ]
    assert [(row.id, row.status_detail) for row in report.failures] == [(str(day.failed["id"]), "Validation error: BR-CO-15")]
    # Only companies that sent this month, busiest first; company 4 sent nothing.
    assert report.month == [MonthSends(day.id(1), 2, 10), MonthSends(day.id(3), 1, 1)]
    assert report.switched_on == [day.id(8)]
    assert report.paused == [day.id(10)]
    # Company 7 asked weeks ago: counted as open, not listed as new.
    assert sorted(report.new_requests, key=lambda row: row.requested_at) == [
      NewRequest(day.id(5), oct_(18, 20), paying=True),
      NewRequest(day.id(6), oct_(18, 21), paying=False),
    ]
    assert report.open_requests == 4
    assert report.inbound == 2
    assert report.names[day.id(1)] == "Säljare AB"

  async def test_throws_when_a_query_fails_so_the_run_is_logged_instead_of_mailing_a_wrong_report(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async with session.begin_nested() as savepoint:
      await session.execute(text("ALTER TABLE peppol_deliveries RENAME TO peppol_deliveries_gone"))
      with pytest.raises(RuntimeError, match='peppol daily report: sends: relation "peppol_deliveries" does not exist'):
        await build_peppol_daily_report(session, NOW)
      await savepoint.rollback()

    async def boom(*_args: Any) -> set[str]:
      raise RuntimeError("boom")

    company = await make_company(session, user)
    await session.execute(text("INSERT INTO peppol_access (company_id, status, requested_at) VALUES (:c, 'requested', :at)"), {"c": company, "at": NOW})
    monkeypatch.setattr(peppol_daily_report, "peppol_paid_company_ids", boom)
    with pytest.raises(RuntimeError, match="peppol daily report: paid plans: boom"):
      await build_peppol_daily_report(session, NOW)


class TestRenderPeppolDailyReport:
  async def test_lists_every_send_with_its_qvalia_id_and_points_to_the_qvalia_dashboard(self, session: AsyncSession, day: Day) -> None:
    subject, body, html = render_peppol_daily_report(await build_peppol_daily_report(session, NOW))

    assert re.search(r"Dagsrapport 19 okt\.: 1 skickade, 1 fel$", subject)
    for part in (
      "11:15 Säljare AB, faktura F-1042 till Kund AB (0007:5560000001), 12\u00a0500\u00a0kr, Qvalia-id qv-123",
      "status failed: Validation error: BR-CO-15",
      "Säljare AB: 2 av 10",
      "Gräns AB: 1 av 1 (gränsen nådd)",
      "Påslagna automatiskt senaste dygnet (1)",
      f"Påslagen AB ({day.id(8)})",
      "Pausade senaste dygnet, abonnemanget slutade (1)",
      f"Pausad AB ({day.id(10)})",
      "Ny Betalande AB: betalar, slås på inom tio minuter",
      "Ny Gratis AB: betalar inte, väntar på ett betalt abonnemang",
      "Mottagna dokument: 2.",
      QVALIA_DASHBOARD_URL,
    ):
      assert part in body
    assert f'href="{QVALIA_DASHBOARD_URL}"' in html

  async def test_says_so_on_a_quiet_day_instead_of_leaving_sections_blank(self) -> None:
    subject, body, _ = render_peppol_daily_report(quiet())
    assert subject.endswith("0 skickade, 0 fel")
    assert "Inga Peppol-fakturor skickades." in body
    assert "Inga fel." in body
    assert "Inga nya förfrågningar som väntar." in body

  async def test_escapes_company_and_buyer_names_in_the_html(self) -> None:
    sent = ReportDelivery(
      id="delivery-1",
      company_id="company-1",
      status="submission_accepted",
      status_at=oct_(18, 9, 15),
      status_detail=None,
      submitted_at=oct_(18, 9, 15),
      provider_submission_id="qv-123",
      recipient_scheme="0007",
      recipient_identifier="5560000001",
      invoice_number="F-1042",
      invoice_total=Decimal(12500),
      invoice_currency="SEK",
      customer_name="<script>x</script>",
    )
    _, _, html = render_peppol_daily_report(quiet(sends=[sent], names={"company-1": "A & B"}))
    assert "<script>" not in html
    assert "A &amp; B" in html


class TestSendPeppolDailyReport:
  @pytest.fixture(autouse=True)
  def _recipients(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PEPPOL_DAILY_REPORT_RECIPIENTS", "a@example.test,b@example.test")

  async def test_mails_the_recipients(self, session: AsyncSession, day: Day, email_service: FakeEmailService) -> None:
    assert await send_peppol_daily_report(session, NOW) == PeppolDailyReportSent(sends=1, failures=1, recipients=2)
    assert [mail.to for mail in email_service.sent] == [["a@example.test", "b@example.test"]]
    assert "Kund AB" in email_service.sent[0].text
    assert "Kund AB" in email_service.sent[0].html

  async def test_skips_without_recipients_or_without_an_email_service_before_reading_anything(
    self, session: AsyncSession, email_service: FakeEmailService, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def read(*_args: Any) -> PeppolDailyReport:
      raise AssertionError("read before the skip")

    monkeypatch.setattr(peppol_daily_report, "build_peppol_daily_report", read)
    monkeypatch.setattr(settings, "PEPPOL_DAILY_REPORT_RECIPIENTS", "")
    assert await send_peppol_daily_report(session, NOW) == PeppolDailyReportNotSent("no_recipients")

    monkeypatch.setattr(settings, "PEPPOL_DAILY_REPORT_RECIPIENTS", "a@example.test")
    email_service.configured = False
    assert await send_peppol_daily_report(session, NOW) == PeppolDailyReportNotSent("email_not_configured")
    assert email_service.sent == []

  async def test_reports_a_failed_send(self, session: AsyncSession, email_service: FakeEmailService) -> None:
    email_service.result = SendEmailResult(success=False, error="rate limited")
    assert await send_peppol_daily_report(session, NOW) == PeppolDailyReportNotSent("send_failed", "rate limited")
