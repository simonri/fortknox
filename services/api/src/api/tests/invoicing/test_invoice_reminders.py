"""Ports of the invoice reminder suites (invoicing.api.02):

- src/app/api/invoices/reminders/action/__tests__/route.test.ts (5): POST /invoices/reminders/action over a real
  reminder row and its invoice. The GET (Fortknox's own) gets two cases, with resolve_brand_for_company mocked.
- src/lib/reminders/__tests__/answer.test.ts (9 of 10): the retry without a note column has no counterpart.
- src/lib/invoices/__tests__/reminders-enabled.test.ts (2), its subject ported early.
"""

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.token_rate_limit import create_token_rate_limiter
from api.invoices import reminder_action_endpoints, reminder_answer
from api.invoices.reminder_answer import ReminderAnswer, load_reminder_answer, record_reminder_answer
from api.invoices.reminders_enabled import reminders_active_for, reminders_sending_enabled
from api.models.user import User
from api.settings import settings
from api.tests.invoicing.conftest import insert_customer, insert_invoice, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/invoices/reminders/action"


async def insert_reminder(
  session: AsyncSession,
  company: UUID,
  user: User,
  currency: str,
  total: int,
  *,
  number: str = "F2026011",
  invoice: dict[str, Any] | None = None,
  language: str = "sv",
  **columns: Any,
) -> str:
  """makeReminderRow: a level-1 reminder with 10 in interest and the 60 kr fee on F2026011 to Erik Andersson."""
  customer = await insert_customer(session, company, user.id, "Erik Andersson", language=language)
  invoice_id = await insert_invoice(
    session,
    company,
    user.id,
    customer_id=customer,
    invoice_number=number,
    invoice_date=date(2026, 4, 15),
    due_date=date(2026, 5, 1),
    currency=currency,
    total=total,
    subtotal=total,
    vat_amount=0,
    **{"status": "overdue", "remaining_amount": total, **(invoice or {})},
  )
  token = uuid4().hex
  values = {
    "invoice_id": invoice_id,
    "user_id": user.id,
    "company_id": company,
    "reminder_level": 1,
    "email_to": "erik@example.test",
    "action_token": token,
    "status": "sent",
    "interest_amount": 10,
    "interest_rate": 0.105,
    "interest_from_date": date(2026, 5, 1),
    "interest_days": 30,
    "reminder_fee": 60,
    **columns,
  }
  if values["status"] == "sent":
    values["sent_at"] = datetime(2026, 6, 1, 8, tzinfo=UTC)
  elif values["status"] == "failed":
    values["failed_at"] = datetime(2026, 6, 1, 8, tzinfo=UTC)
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


# ── lib/reminders/__tests__/answer.test.ts ─────────────────────────────────────────────────────────────────────


async def answer(session: AsyncSession, token: str) -> ReminderAnswer:
  found = await load_reminder_answer(session, token)
  assert found is not None
  return found


async def reminder_row(session: AsyncSession, token: str) -> Any:
  return (
    await session.execute(
      text("SELECT response_type, response_at, response_note, action_token_used FROM invoice_reminders WHERE action_token = :t"), {"t": token}
    )
  ).one()


PLAIN: dict[str, Any] = {"interest_amount": 0, "interest_rate": None, "interest_days": None, "reminder_fee": 0}


@pytest.mark.asyncio
class TestLoadReminderAnswer:
  async def test_shows_what_is_left_to_pay_in_the_customer_language(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, company_name="Säljaren AB", ore_rounding=False)
    token = await insert_reminder(
      session, company, user, "SEK", 12_500, invoice={"status": "partially_paid", "paid_amount": 10_000, "remaining_amount": 2_500}, language="en", **PLAIN
    )
    found = await answer(session, token)
    assert found.company_id == str(company)
    expected = {
      "language": "en",
      "companyName": "Säljaren AB",
      "invoiceNumber": "F2026011",
      "amount": 12_500,
      "paid": 10_000,
      "remaining": 2_500,
      "totalDue": 2_500,
      "feeDueSeparately": 0,
      "alreadyResponded": False,
    }
    assert {k: found.view[k] for k in expected} == expected

  async def test_opens_the_link_of_a_mail_the_provider_took_even_when_the_row_never_reached_sent(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    for level, (status, message_id, opens) in enumerate(
      [("sent", None, True), ("reserved", "msg-1", True), ("failed", "msg-2", True), ("reserved", None, False), ("failed", None, False)]
    ):
      token = await insert_reminder(session, company, user, "SEK", 1_000, number=f"F-{level}", status=status, provider_message_id=message_id)
      assert (await load_reminder_answer(session, token) is not None) is opens, (status, message_id)

  async def test_keeps_the_old_senders_fee_and_interest_the_fee_apart_on_a_foreign_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    sek = (await answer(session, await insert_reminder(session, company, user, "SEK", 12_500))).view
    assert (sek["remaining"], sek["totalDue"], sek["feeDueSeparately"]) == (12_500, 12_570, 0)
    token = await insert_reminder(session, company, user, "EUR", 1_000, number="F-EUR", **{**PLAIN, "reminder_fee": 60})
    eur = (await answer(session, token)).view
    assert (eur["currency"], eur["totalDue"], eur["feeDueSeparately"], eur["reminderFeeCurrency"]) == ("EUR", 1_000, 60, "SEK")

  async def test_owes_nothing_once_the_books_say_the_invoice_is_paid(self, session: AsyncSession, company: UUID, user: User) -> None:
    token = await insert_reminder(session, company, user, "SEK", 12_500, invoice={"status": "paid", "paid_amount": 12_500, "remaining_amount": 0}, **PLAIN)
    view = (await answer(session, token)).view
    assert (view["remaining"], view["paid"], view["closedAs"]) == (0, 12_500, None)

  async def test_owes_nothing_on_a_closed_invoice_without_calling_it_paid(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Only a recorded customer loss writes an invoice off; the row is what this reads.
    await session.execute(text("ALTER TABLE invoices DISABLE TRIGGER guard_invoice_written_off_status"))
    for status in ("credited", "cancelled", "written_off"):
      # Crediting changes the status, not remaining_amount.
      token = await insert_reminder(session, company, user, "SEK", 12_500, number=f"F-{status}", invoice={"status": status, "remaining_amount": 12_500})
      view = (await answer(session, token)).view
      assert (view["closedAs"], view["remaining"], view["paid"], view["totalDue"], view["feeDueSeparately"]) == (status, 0, 0, 0, 0)
    view = (await answer(session, await insert_reminder(session, company, user, "SEK", 12_500, number="F-open", **PLAIN))).view
    assert (view["closedAs"], view["remaining"]) == (None, 12_500)

  async def test_knows_no_other_token(self, session: AsyncSession) -> None:
    assert await load_reminder_answer(session, "nope") is None


@pytest.mark.asyncio
class TestRecordReminderAnswer:
  NOW = datetime(2026, 12, 20, 9, tzinfo=UTC)

  async def test_records_the_answer_and_the_note_once(self, session: AsyncSession, company: UUID, user: User) -> None:
    token = await insert_reminder(session, company, user, "SEK", 1_000)
    assert await record_reminder_answer(session, token=token, action="disputed", note="Fel antal timmar", now=self.NOW) == "recorded"
    assert tuple(await reminder_row(session, token)) == ("disputed", self.NOW, "Fel antal timmar", True)

  async def test_refuses_an_unknown_token_and_a_used_link(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert await record_reminder_answer(session, token="x", action="marked_paid", note=None, now=self.NOW) == "not_found"
    token = await insert_reminder(session, company, user, "SEK", 1_000, action_token_used=True)
    assert await record_reminder_answer(session, token=token, action="marked_paid", note=None, now=self.NOW) == "already_answered"
    assert (await reminder_row(session, token)).response_type is None

  async def test_answers_already_answered_when_another_answer_won_the_race(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    token = await insert_reminder(session, company, user, "SEK", 1_000)
    real = reminder_answer._find_sent_reminder

    async def then_another_answers(session: AsyncSession, token: str) -> Any:
      found = await real(session, token)
      await session.execute(text("UPDATE invoice_reminders SET action_token_used = true, response_type = 'disputed' WHERE action_token = :t"), {"t": token})
      return found

    monkeypatch.setattr(reminder_answer, "_find_sent_reminder", then_another_answers)
    assert await record_reminder_answer(session, token=token, action="marked_paid", note=None, now=self.NOW) == "already_answered"
    assert (await reminder_row(session, token)).response_type == "disputed"


# ── action/__tests__/route.test.ts ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestReminderActionGet:
  """Fortknox's own read for /invoice-action/$token (Accounted's page is a server component over the same two calls)."""

  async def test_returns_400_without_a_token_and_404_for_an_unknown_one(self, client: httpx.AsyncClient) -> None:
    assert (await client.get(URL)).status_code == 400
    res = await client.get(URL, params={"token": "tok-1"})
    assert (res.status_code, res.json()) == (404, {"error": "LINK_INVALID"})

  async def test_returns_the_view_and_the_company_brand_when_one_exists(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, brands: BrandMock
  ) -> None:
    token = await insert_reminder(session, company, user, "SEK", 10_000)
    res = await client.get(URL, params={"token": token})
    assert res.status_code == 200
    assert res.json()["view"]["totalDue"] == 10_070
    assert res.json()["brand"] is None

    brands.brand = SimpleNamespace(app_name="Siffra", logo_url="https://cdn.example/siffra.png", brand_color="#123456", domain="app.siffra.se")
    body = (await client.get(URL, params={"token": token})).json()
    assert [str(c) for c in brands.calls] == [str(company)] * 2
    assert body["brand"] == {"appName": "Siffra", "logoUrl": "https://cdn.example/siffra.png"}


@pytest.fixture(autouse=True)
def fresh_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
  """The route's budgets are process-local: each test starts with its own."""
  monkeypatch.setattr(reminder_action_endpoints, "token_limiter", create_token_rate_limiter(max=10, window_ms=600_000))
  monkeypatch.setattr(reminder_action_endpoints, "client_limiter", create_token_rate_limiter(max=60, window_ms=600_000))


@pytest.mark.asyncio
class TestReminderActionPost:
  async def test_validates_the_token_the_action_and_the_note(self, client: httpx.AsyncClient) -> None:
    for body, code in [
      ({"action": "marked_paid"}, "TOKEN_MISSING"),
      (None, "TOKEN_MISSING"),
      ({"token": "tok", "action": "paid_twice"}, "ACTION_INVALID"),
      ({"token": "tok", "action": "disputed", "note": 42}, "NOTE_INVALID"),
      ({"token": "tok", "action": "disputed", "note": "x" * 1001}, "NOTE_TOO_LONG"),
    ]:
      res = await client.post(URL, content=json.dumps(body), headers={"content-type": "application/json"})
      assert (res.status_code, res.json()) == (400, {"error": code})
    res = await client.post(URL, content=b"{", headers={"content-type": "application/json"})
    assert (res.status_code, res.json()) == (400, {"error": "INVALID_BODY"})

  async def test_records_an_answer_with_its_note(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    token = await insert_reminder(session, company, user, "SEK", 10_000)
    res = await client.post(URL, json={"token": token, "action": "disputed", "note": "  Fel antal timmar  "})
    assert (res.status_code, res.json()) == (200, {"success": True})
    row = await reminder_row(session, token)
    assert (row.response_type, row.response_note, row.action_token_used) == ("disputed", "Fel antal timmar", True)
    assert row.response_at is not None

  async def test_answers_404_for_an_unknown_link_and_409_for_a_used_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    assert (await client.post(URL, json={"token": "nope", "action": "marked_paid"})).status_code == 404
    token = await insert_reminder(session, company, user, "SEK", 10_000, action_token_used=True)
    res = await client.post(URL, json={"token": token, "action": "marked_paid"})
    assert (res.status_code, res.json()) == (409, {"error": "ALREADY_ANSWERED"})

  async def test_answers_429_once_a_link_is_over_its_budget_before_reading_the_database(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    token = await insert_reminder(session, company, user, "SEK", 10_000, action_token_used=True)
    for _ in range(10):
      assert (await client.post(URL, json={"token": token, "action": "marked_paid"})).status_code == 409

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
      raise AssertionError("read the database over budget")

    monkeypatch.setattr(reminder_action_endpoints, "record_reminder_answer", unreachable)
    res = await client.post(URL, json={"token": token, "action": "marked_paid"})
    assert (res.status_code, res.json()) == (429, {"error": "RATE_LIMITED"})

  async def test_answers_429_to_a_client_trying_one_made_up_token_after_another(self, client: httpx.AsyncClient) -> None:
    async def guess(n: int, ip: str) -> int:
      res = await client.post(URL, json={"token": f"guess-{n}", "action": "marked_paid"}, headers={"x-forwarded-for": ip})
      return res.status_code

    for n in range(60):
      assert await guess(n, "203.0.113.7") == 404
    assert await guess(60, "203.0.113.7") == 429
    # Another network keeps its own budget.
    assert await guess(61, "198.51.100.7") == 404


# ── reminders-enabled.test.ts ───────────────────────────────────────────────────────────────────────────────────


class TestRemindersActiveFor:
  def test_is_false_for_every_company_while_the_product_wide_switch_is_off(self) -> None:
    # REMINDERS_SENDING_ENABLED is unset in tests.
    assert reminders_sending_enabled() is False
    for setting in (True, False, None):
      assert reminders_active_for(setting) is False

  def test_follows_the_company_toggle_once_sending_is_on_a_missing_value_counting_as_off(self) -> None:
    assert reminders_active_for(True, True) is True
    assert reminders_active_for(None, True) is False
    assert reminders_active_for(False, True) is False

  @pytest.mark.parametrize(("value", "on"), [("true", True), ("", False), ("1", False), ("TRUE", False)])
  def test_the_operators_variable_switches_sending_on_only_for_exactly_true(self, monkeypatch: pytest.MonkeyPatch, value: str, on: bool) -> None:
    monkeypatch.setattr(settings, "REMINDERS_SENDING_ENABLED", value)
    assert (reminders_sending_enabled(), reminders_active_for(True), reminders_active_for(None)) == (on, on, False)
