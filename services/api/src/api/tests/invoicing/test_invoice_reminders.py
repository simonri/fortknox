"""Ports of the invoice reminder suites (invoicing.api.02):

- src/app/api/invoices/reminders/action/__tests__/route.test.ts (7): GET /invoices/reminders/action over a real
  reminder row and its invoice; resolveBrandForCompany is mocked as in the TS. The POST (untested in Accounted) gets
  four cases of its own.
- src/app/api/invoices/reminders/cron/__tests__/route.test.ts (5): the route is the `invoices.reminders` actor
  (send_invoice_reminders); the flag-flipped cases patch the flag and the processor (the TS's vi.doMock), the 503 is the
  `disabled` summary and the refused run raises.
- src/lib/invoices/__tests__/reminders-enabled.test.ts (2), its subject ported early.
"""

from datetime import date
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import jobs as invoice_jobs
from api.invoices import reminder_action_endpoints, reminders_enabled
from api.invoices import service as invoices_service
from api.invoices.reminders_enabled import REMINDERS_SENDING_ENABLED, reminders_active_for
from api.models.user import User
from api.tests.invoicing.conftest import FakeEmailService, insert_customer, insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/invoices/reminders/action"


async def insert_reminder(session: AsyncSession, company: UUID, user: User, currency: str, total: int, **columns: Any) -> str:
  """makeReminderRow: a level-1 reminder with 10 in interest and the 60 kr fee on F2026011 to Erik Andersson."""
  customer = await insert_customer(session, company, user.id, "Erik Andersson")
  invoice_id = await insert_invoice(
    session,
    company,
    user.id,
    customer_id=customer,
    status="overdue",
    invoice_number="F2026011",
    invoice_date=date(2026, 4, 15),
    due_date=date(2026, 5, 1),
    currency=currency,
    total=total,
    subtotal=total,
    vat_amount=0,
  )
  token = uuid4().hex
  values = {
    "invoice_id": invoice_id,
    "user_id": user.id,
    "company_id": company,
    "reminder_level": 1,
    "email_to": "erik@example.test",
    "action_token": token,
    "interest_amount": 10,
    "interest_rate": 0.105,
    "interest_from_date": date(2026, 5, 1),
    "interest_days": 30,
    "reminder_fee": 60,
    **columns,
  }
  await session.execute(text(f"INSERT INTO invoice_reminders ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return token


class BrandMock:
  """The TS's mocked resolveBrandForCompany: records the company ids it is asked for and answers `brand`."""

  def __init__(self) -> None:
    self.calls: list[Any] = []
    self.brand: Any = None

  async def __call__(self, company_id: Any, *, session: Any = None) -> Any:
    self.calls.append(company_id)
    return self.brand


@pytest.fixture
def brands(monkeypatch: pytest.MonkeyPatch) -> BrandMock:
  mock = BrandMock()
  monkeypatch.setattr(reminder_action_endpoints, "resolve_brand_for_company", mock)
  return mock


# ── action/__tests__/route.test.ts ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestReminderActionGet:
  async def test_returns_400_without_a_token(self, client: httpx.AsyncClient) -> None:
    assert (await client.get(URL)).status_code == 400

  async def test_returns_404_for_an_unknown_token(self, client: httpx.AsyncClient) -> None:
    assert (await client.get(URL, params={"token": "tok-1"})).status_code == 404

  async def test_folds_the_fee_into_the_total_for_a_sek_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, brands: BrandMock
  ) -> None:
    token = await insert_reminder(session, company, user, "SEK", 10_000)
    res = await client.get(URL, params={"token": token})
    assert res.status_code == 200
    body = res.json()
    assert (body["currency"], body["reminderFee"], body["reminderFeeCurrency"]) == ("SEK", 60, "SEK")
    assert (body["totalDue"], body["feeDueSeparately"]) == (10_070, 0)
    assert (body["invoiceNumber"], body["customerName"], body["reminderLevel"], body["alreadyResponded"]) == ("F2026011", "Erik Andersson", 1, False)

  async def test_never_sums_the_sek_fee_into_a_eur_total(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, brands: BrandMock
  ) -> None:
    token = await insert_reminder(session, company, user, "EUR", 1_000)
    body = (await client.get(URL, params={"token": token})).json()
    assert body["currency"] == "EUR"
    # 1000 EUR + 10 EUR interest; the 60 kr fee stays out of the EUR figure.
    assert (body["totalDue"], body["feeDueSeparately"], body["reminderFeeCurrency"]) == (1_010, 60, "SEK")

  async def test_always_reports_the_fee_currency_as_sek(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, brands: BrandMock
  ) -> None:
    token = await insert_reminder(session, company, user, "USD", 500)
    body = (await client.get(URL, params={"token": token})).json()
    assert (body["reminderFeeCurrency"], body["reminderFee"], body["totalDue"]) == ("SEK", 60, 510)

  async def test_returns_the_company_brand_for_the_public_page_when_one_exists(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, brands: BrandMock
  ) -> None:
    brands.brand = SimpleNamespace(app_name="Siffra", logo_url="https://cdn.example/siffra.png", brand_color="#123456", domain="app.siffra.se")
    token = await insert_reminder(session, company, user, "SEK", 10_000)
    body = (await client.get(URL, params={"token": token})).json()
    assert [str(c) for c in brands.calls] == [str(company)]
    assert body["brand"] == {"appName": "Siffra", "logoUrl": "https://cdn.example/siffra.png", "brandColor": "#123456"}

  async def test_returns_brand_null_for_a_brandless_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, brands: BrandMock
  ) -> None:
    token = await insert_reminder(session, company, user, "SEK", 10_000)
    assert (await client.get(URL, params={"token": token})).json()["brand"] is None


@pytest.mark.asyncio
class TestReminderActionPost:
  async def test_returns_400_without_a_token_or_with_an_unknown_action(self, client: httpx.AsyncClient) -> None:
    assert (await client.post(URL, json={"action": "marked_paid"})).json() == {"error": "Token saknas"}
    res = await client.post(URL, json={"token": "t", "action": "paid"})
    assert (res.status_code, res.json()) == (400, {"error": "Ogiltig åtgärd"})

  async def test_returns_404_for_an_unknown_token(self, client: httpx.AsyncClient) -> None:
    res = await client.post(URL, json={"token": "nope", "action": "disputed"})
    assert (res.status_code, res.json()) == (404, {"error": "Ogiltig eller utgången länk"})

  async def test_records_the_answer_once_and_refuses_the_link_after(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    token = await insert_reminder(session, company, user, "SEK", 10_000)
    res = await client.post(URL, json={"token": token, "action": "marked_paid"})
    assert res.json() == {"success": True, "message": "Tack! Vi har noterat att du har betalat fakturan."}
    row = (
      await session.execute(text("SELECT response_type, response_at, action_token_used FROM invoice_reminders WHERE action_token = :t"), {"t": token})
    ).one()
    assert (row.response_type, row.action_token_used) == ("marked_paid", True)
    assert row.response_at is not None
    again = await client.post(URL, json={"token": token, "action": "disputed"})
    assert (again.status_code, again.json()) == (400, {"error": "Denna länk har redan använts"})

  async def test_answers_500_on_a_null_body(self, client: httpx.AsyncClient) -> None:
    # `const { token, action } = body` throws on null: the outer catch answers, not the token check.
    res = await client.post("/invoices/reminders/action", content=b"null", headers={"content-type": "application/json"})
    assert (res.status_code, res.json()) == (500, {"error": "Ett fel uppstod"})

  async def test_answers_500_on_a_body_that_is_not_json(self, client: httpx.AsyncClient) -> None:
    res = await client.post(URL, content=b"{", headers={"content-type": "application/json"})
    assert (res.status_code, res.json()) == (500, {"error": "Ett fel uppstod"})


# ── cron/__tests__/route.test.ts ────────────────────────────────────────────────────────────────────────────────


class TestRemindersSendingEnabledFlag:
  def test_is_off_re_enabling_automatic_reminder_sending_is_a_deliberate_founder_decision(self) -> None:
    assert REMINDERS_SENDING_ENABLED is False


@pytest.fixture
def processor(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  calls: list[Any] = []
  summary: dict[str, Any] = {
    "processed": 2,
    "sent": 1,
    "failed": 1,
    "results": [
      {"invoiceId": "inv-1", "invoiceNumber": "F-1001", "customerEmail": "kund@testbrand.example", "reminderLevel": 1, "success": True},
      {"invoiceId": "inv-2", "invoiceNumber": "F-1002", "customerEmail": "kund2@testbrand.example", "reminderLevel": 2, "success": False, "error": "bounce"},
    ],
  }

  async def process() -> dict[str, Any]:
    calls.append(True)
    return summary

  monkeypatch.setattr(invoices_service, "process_overdue_reminders", process)
  return calls


@pytest.mark.asyncio
class TestReminderJobDisabled:
  async def test_returns_disabled_and_never_invokes_the_reminder_processor(self, processor: list[Any]) -> None:
    result = await invoice_jobs.send_invoice_reminders()
    assert result.disabled is True
    assert processor == []

  async def test_the_actor_is_the_one_gated_body_and_is_unscheduled(self) -> None:
    # POST mirrored GET (the operator's manual trigger): here the actor is the only entry, with no cron trigger.
    from api.worker import broker

    declared = broker.get_actor("invoices.reminders")
    assert declared.options.get("cron_trigger") is None
    assert invoice_jobs.invoices_reminders.__wrapped__ is not None  # type: ignore[attr-defined]


@pytest.mark.asyncio
class TestReminderJobEnabled:
  @pytest.fixture(autouse=True)
  def flag_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reminders_enabled, "REMINDERS_SENDING_ENABLED", True)

  async def test_runs_the_reminder_pipeline_and_reports_the_summary(self, processor: list[Any], email_service: FakeEmailService) -> None:
    result = await invoice_jobs.send_invoice_reminders()
    assert processor == [True]
    assert (result.success, result.processed, result.sent, result.failed) == (True, 2, 1, 1)
    assert result.results == [
      {"invoiceNumber": "F-1001", "reminderLevel": 1, "success": True},
      {"invoiceNumber": "F-1002", "reminderLevel": 2, "success": False, "error": "bounce"},
    ]

  async def test_still_refuses_to_run_when_the_email_service_is_not_configured(self, processor: list[Any], email_service: FakeEmailService) -> None:
    email_service.configured = False
    with pytest.raises(invoice_jobs.EmailServiceNotConfiguredError):
      await invoice_jobs.send_invoice_reminders()
    assert processor == []


# ── reminders-enabled.test.ts ───────────────────────────────────────────────────────────────────────────────────


class TestRemindersActiveFor:
  def test_is_false_for_every_company_while_the_product_wide_switch_is_off(self) -> None:
    assert REMINDERS_SENDING_ENABLED is False
    for setting in (True, False, None):
      assert reminders_active_for(setting) is False

  def test_follows_the_company_toggle_once_sending_is_on(self) -> None:
    assert reminders_active_for(True, True) is True
    assert reminders_active_for(None, True) is True
    assert reminders_active_for(False, True) is False
