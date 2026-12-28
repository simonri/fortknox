"""Port of src/lib/reminders/__tests__/batch-commit.test.ts, over the real database with the send patched, as the TS mocked it."""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import reminders_dispatch
from api.invoices.reminders_batch import reminder_batch_title
from api.invoices.reminders_batch_commit import commit_reminder_daily_batch, reminder_batch_approval_refusal, reminder_skip_reason
from api.invoices.reminders_fake_channel import FakeReminderChannel
from api.models.user import User
from api.tests.fixtures.pg import as_user
from api.tests.invoicing.conftest import set_role, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"


def item(invoice_id: str, **overrides: Any) -> dict[str, Any]:
  return {
    "kind": "reminder",
    "invoice_id": invoice_id,
    "invoice_number": "F-1",
    "customer_name": "Kund AB",
    "recipient": "kund@example.se",
    "due_date": "2026-12-02",
    "level": 1,
    "remaining_amount": 1250,
    "currency": "SEK",
    "bank": "fresh",
    **overrides,
  }


PARAMS = {"batch_date": "2026-12-17", "items": [item(A), item(B, bank="no_bank", level=2), item(C)], "excluded": []}


class Sends:
  """dispatchReminder's queued outcomes, and what it was asked."""

  def __init__(self) -> None:
    self.answers: list[Any] = []
    self.asked: list[dict[str, Any]] = []

  async def __call__(self, _session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
    self.asked.append({key: kwargs[key] for key in ("company_id", "invoice_id", "level", "actor_user_id", "mode", "bank_attested")})
    answer = self.answers.pop(0)
    if isinstance(answer, Exception):
      raise answer
    assert isinstance(answer, dict)
    return answer


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> Sends:
  sends = Sends()
  monkeypatch.setattr(reminders_dispatch, "dispatch_reminder", sends)
  return sends


async def staged(session: AsyncSession, company: UUID, user: User) -> UUID:
  operation = uuid4()
  await session.execute(
    text("""INSERT INTO pending_operations (id, company_id, user_id, operation_type, status, title, params)
            VALUES (:id, :c, :u, 'reminder_daily_batch', 'pending', 'Påminnelser', '{}')"""),
    {"id": operation, "c": company, "u": user.id},
  )
  return operation


@pytest.mark.asyncio
class TestApprovalRefusal:
  @pytest.fixture
  def ask(self, session: AsyncSession, company: UUID, user: User) -> Callable[..., Any]:
    async def ask(*, on: bool | None, role: str = "admin", sending: bool = True) -> Any:
      await upsert_settings(session, company, user.id, send_invoice_reminders=on)
      await set_role(session, company, user.id, role)
      async with as_user(session, user.id, company):
        return await reminder_batch_approval_refusal(session, company, sending_enabled=sending)

    return ask

  @pytest.mark.parametrize("role", ["owner", "admin"])
  async def test_lets_an_owner_or_administrator_approve_while_reminders_are_on(self, ask: Callable[..., Any], role: str) -> None:
    assert await ask(on=True, role=role) is None

  async def test_refuses_anyone_else_and_a_batch_of_a_company_that_turned_reminders_off(self, ask: Callable[..., Any]) -> None:
    refused = await ask(on=True, role="member")
    assert (refused["code"], refused["status"]) == ("COLLECTION_BATCH_ADMIN_ONLY", 403)
    off = await ask(on=False)
    assert (off["code"], off["status"]) == ("REMINDERS_OFF", 409)
    assert "avstängda" in off["messageSv"]
    assert (await ask(on=True, sending=False))["code"] == "REMINDERS_OFF"


@pytest.mark.asyncio
class TestCommit:
  async def commit(self, session: AsyncSession, company: UUID, user: User, operation: UUID, params: Any = PARAMS) -> Any:
    return await commit_reminder_daily_batch(session, company_id=company, user_id=user.id, operation_id=operation, params=params, channel=FakeReminderChannel())

  async def test_sends_the_items_less_the_ones_taken_out_attesting_the_bank_the_reviewer_saw_unchecked(
    self, session: AsyncSession, company: UUID, user: User, sends: Sends
  ) -> None:
    operation = await staged(session, company, user)
    await session.execute(
      text("""INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by)
              VALUES (:c, :o, :gone, 'reminder', :u), (:c, :o, :kept, 'open', :u)"""),
      {"c": company, "o": operation, "gone": UUID(C), "kept": UUID(A), "u": user.id},
    )
    sends.answers = [
      {"status": "sent", "reminderId": "rem-a", "level": 1, "providerMessageId": "m-a", "recorded": True},
      {"status": "sent", "reminderId": "rem-b", "level": 2, "providerMessageId": "m-b", "recorded": True},
    ]
    assert await self.commit(session, company, user, operation) == {
      "ok": True,
      "data": {
        "batch_date": "2026-12-17",
        "sent": [{"invoice_id": A, "level": 1, "reminder_id": "rem-a"}, {"invoice_id": B, "level": 2, "reminder_id": "rem-b"}],
        "skipped": [],
        "sent_count": 2,
        "skipped_count": 0,
      },
    }
    asked = {"company_id": company, "actor_user_id": user.id, "mode": "approved"}
    assert sends.asked == [
      {**asked, "invoice_id": A, "level": 1, "bank_attested": False},
      {**asked, "invoice_id": B, "level": 2, "bank_attested": True},
    ]

  async def test_reports_each_item_that_did_not_go_out_with_one_reason_and_goes_on_after_an_error(
    self, session: AsyncSession, company: UUID, user: User, sends: Sends
  ) -> None:
    sends.answers = [
      RuntimeError("database down"),
      {"status": "failed", "reminderId": "rem-b", "code": "EMAIL_SEND_FAILED", "outcomeUnknown": False},
      {"status": "skipped", "reason": "paid"},
    ]
    outcome = await self.commit(session, company, user, await staged(session, company, user))
    assert outcome["data"]["skipped"] == [
      {"invoice_id": A, "reason": "error", "code": "INTERNAL_ERROR"},
      {"invoice_id": B, "reason": "failed", "code": "EMAIL_SEND_FAILED"},
      {"invoice_id": C, "reason": "paid", "code": "paid"},
    ]
    assert (outcome["data"]["sent_count"], outcome["data"]["skipped_count"]) == (0, 3)

  async def test_refuses_params_that_are_not_a_reminder_batch(self, session: AsyncSession, company: UUID, user: User, sends: Sends) -> None:
    for params in ({"batch_date": "nope"}, {**PARAMS, "items": [item(A, level=4)]}, {**PARAMS, "items": [item(A, kind="open")]}, None):
      outcome = await self.commit(session, company, user, uuid4(), params)
      assert (outcome["ok"], outcome["code"], outcome["status"]) == (False, "VALIDATION_ERROR", 422)
    assert sends.asked == []


class TestSkipReason:
  @pytest.mark.parametrize(("reason", "reads"), [("possible_payment", "bank"), ("bank_not_fresh", "bank"), ("response", "changed"), ("changed", "changed")])
  def test_reads_a_possible_payment_or_an_unchecked_bank_as_the_bank_and_the_rest_as_changed(self, reason: str, reads: str) -> None:
    assert reminder_skip_reason({"status": "skipped", "reason": reason}) == reads


class TestTitle:
  """reminderBatchTitle (batch.ts has no TS suite of its own)."""

  @pytest.mark.parametrize(
    ("count", "unconfirmed", "title"),
    [
      (1, 0, "Påminnelser 2026-12-17: 1 faktura att granska"),
      (2, 5, "Påminnelser 2026-12-17: 2 fakturor att granska"),
      (0, 0, "Påminnelser 2026-12-17: 0 fakturor att granska"),
      (0, 1, "Påminnelser 2026-12-17: 1 påminnelse att kontrollera"),
      (0, 2, "Påminnelser 2026-12-17: 2 påminnelser att kontrollera"),
    ],
  )
  def test_counts_the_invoices_or_what_nobody_knows(self, count: int, unconfirmed: int, title: str) -> None:
    assert reminder_batch_title("2026-12-17", count, unconfirmed) == title
