"""Port of src/lib/reminders/__tests__/dispatch.test.ts over the real database: the TS mocked the facts and the bank check, the rows
behind them stand here."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices import reminders_dispatch
from api.invoices.archived_invoice_pdf import ArchivedInvoicePdf
from api.invoices.reminders_channel import ReminderChannelError
from api.mailer.service import EmailAttachment
from api.models.user import User
from api.tests.invoicing.conftest import refuse
from api.tests.invoicing.reminders_world import NOW, ReminderWorld, create_reminder_world
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> ReminderWorld:
  return await create_reminder_world(session, company, user.id)


def skipped(reason: str) -> dict[str, str]:
  return {"status": "skipped", "reason": reason}


async def possible_payment(world: ReminderWorld) -> None:
  await world.run(
    """INSERT INTO transactions (company_id, user_id, date, amount, currency, description)
       VALUES (:c, :u, '2026-12-16', 1250, 'SEK', 'Betalning F-1042')""",
    c=world.company,
    u=world.user,
  )


class TestGates:
  async def test_sends_nothing_and_reads_nothing_while_the_product_switch_is_off(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(*_: Any) -> None:
      raise AssertionError("read")

    monkeypatch.setattr(reminders_dispatch, "load_reminder_context", read)
    assert await world.dispatch(sending_enabled=False) == skipped("sending_off")
    assert await world.reminders() == []

  @pytest.mark.parametrize("mode", ["approved", "automatic", "manual"])
  async def test_never_reminds_for_an_archived_reset_or_sandbox_company(self, world: ReminderWorld, mode: str) -> None:
    await world.set("companies", world.company, archived_at=NOW)
    assert await world.dispatch(mode=mode) == skipped("company_inactive")

  async def test_runs_the_ladder_only_where_the_company_turned_reminders_on(self, world: ReminderWorld) -> None:
    """A pick needs only the product switch."""
    await world.settings(send_invoice_reminders=False, reminders_enabled_at=None)
    assert await world.dispatch() == skipped("reminders_off")
    assert await world.dispatch(mode="automatic") == skipped("reminders_off")
    assert (await world.dispatch(mode="manual"))["status"] == "sent"

  async def test_re_decides_from_fresh_facts(self, world: ReminderWorld) -> None:
    assert await world.dispatch(level=2) == skipped("changed")
    await world.set("invoices", world.invoice, status="paid", paid_amount=1250, remaining_amount=0)
    assert await world.dispatch() == skipped("paid")
    assert await world.reminders() == []

  async def test_stops_on_a_possible_payment_in_the_bank_whoever_approved(self, world: ReminderWorld) -> None:
    await possible_payment(world)
    assert await world.dispatch(bank_attested=True) == skipped("possible_payment")

  @pytest.mark.parametrize("outcome", ["stale", "no_bank"])
  async def test_needs_a_fresh_bank_or_a_person_who_approved_with_that_shown(self, world: ReminderWorld, outcome: str) -> None:
    """Never in automatic mode."""
    if outcome == "stale":
      await world.set("bank_connections", world.bank, last_synced_at=NOW - timedelta(hours=25))
    else:
      await world.run("UPDATE cash_accounts SET bank_connection_id = NULL WHERE company_id = :c", c=world.company)
    assert await world.dispatch() == skipped("bank_not_fresh")
    assert await world.dispatch(mode="automatic", bank_attested=True) == skipped("bank_not_fresh")
    assert (await world.dispatch(bank_attested=True))["status"] == "sent"

  async def test_sends_the_level_the_policy_decides_when_a_persons_pick_names_none(self, world: ReminderWorld) -> None:
    outcome = await world.dispatch(level=None, mode="manual")
    assert (outcome["status"], outcome["level"]) == ("sent", 1)
    assert [(r["reminder_level"], r["mode"]) for r in await world.reminders()] == [(1, "manual")]

  @pytest.mark.parametrize(
    "on_record",
    [
      {"status": "sent", "sent_at": NOW},
      {"status": "reserved"},
      {"status": "failed", "failed_at": NOW, "error_code": "X", "outcome_unknown": True},
      {"status": "failed", "failed_at": NOW, "error_code": "X"},
    ],
  )
  async def test_sends_nothing_when_the_level_is_already_on_record(self, world: ReminderWorld, on_record: dict[str, Any]) -> None:
    """Another attempt reserves the level after this one decided: only a row the provider refused could be taken back."""

    async def base_url(_company: UUID) -> str:
      await world.reminder(1, **on_record)
      return "https://app.fortknox.example"

    assert await world.dispatch(base_url=base_url) == skipped("already_sent")
    assert world.channel.sent == []
    assert [r["status"] for r in await world.reminders()] == [on_record["status"]]

  async def test_takes_back_a_row_whose_send_the_provider_refused_and_sends_under_it(self, world: ReminderWorld) -> None:
    await world.reminder(
      1, status="failed", outcome_unknown=False, error_code="EMAIL_SEND_FAILED", failed_at=NOW - timedelta(days=1), mode="automatic", email_to="old@example.se"
    )
    [before] = await world.reminders()
    world.channel.failure = ReminderChannelError("EMAIL_SEND_THREW", outcome_unknown=True)
    outcome = await world.dispatch()
    assert outcome["reminderId"] == before["id"]
    [row] = await world.reminders()
    assert (row["mode"], row["email_to"], row["outcome_unknown"], datetime.fromisoformat(row["reserved_at"])) == ("approved", "kund@example.se", True, NOW)

  async def test_clears_the_refusal_from_the_row_it_takes_back(self, world: ReminderWorld) -> None:
    await world.reminder(1, status="failed", outcome_unknown=False, error_code="EMAIL_SEND_FAILED", failed_at=NOW - timedelta(days=1))
    assert (await world.dispatch())["status"] == "sent"
    [row] = await world.reminders()
    assert (row["status"], row["failed_at"], row["error_code"], row["outcome_unknown"]) == ("sent", None, None, None)
    assert "/invoice-action/tok-1" in world.channel.sent[0].html

  @pytest.mark.parametrize("fact", ["imported", "not_delivered", "no_history"])
  async def test_in_automatic_mode_sends_only_for_an_invoice_issued_and_delivered_from_here(self, world: ReminderWorld, fact: str) -> None:
    """Picked once from the invoice: on the ladder, but the next level waits for a person."""
    if fact == "imported":
      await world.imported()
    elif fact == "not_delivered":
      await world.run("UPDATE invoice_deliveries SET provider_status = 'bounced' WHERE invoice_id = :i", i=world.invoice)
    else:
      await world.run("ALTER TABLE invoice_deliveries DISABLE TRIGGER USER")
      await world.run("DELETE FROM invoice_deliveries WHERE invoice_id = :i", i=world.invoice)
    await world.set("invoices", world.invoice, due_date=date(2026, 11, 2))
    await world.reminder(1, sent_at=datetime(2026, 11, 17, 9, tzinfo=UTC), provider_status="delivered")
    assert await world.dispatch(level=2, mode="automatic") == skipped("needs_person")
    assert len(await world.reminders()) == 1
    # A person's approval sends it.
    outcome = await world.dispatch(level=2)
    assert (outcome["status"], outcome["level"]) == ("sent", 2)


class TestTheSend:
  async def test_reserves_the_row_sends_to_the_customer_with_the_copies_and_records_it_as_sent(self, world: ReminderWorld) -> None:
    outcome = await world.dispatch()
    [row] = await world.reminders()
    assert outcome == {"status": "sent", "reminderId": row["id"], "level": 1, "providerMessageId": "fake-1", "recorded": True}
    [message] = world.channel.sent
    expected = {
      "invoice_id": str(world.invoice),
      "company_id": str(world.company),
      "user_id": str(world.user),
      "reminder_level": 1,
      "mode": "approved",
      "status": "sent",
      "email_to": "kund@example.se",
      "subject": message.subject,
      "provider": "fake",
      "provider_message_id": "fake-1",
    }
    assert {key: row[key] for key in expected} == expected
    assert datetime.fromisoformat(row["sent_at"]) == datetime.fromisoformat(row["reserved_at"]) == NOW
    assert (message.to, message.cc, message.bcc) == (["kund@example.se"], ["ekonomi@kund.se"], [])
    assert (message.reply_to, message.from_name) == ("faktura@saljaren.se", "Säljaren AB")
    assert message.subject.startswith("Vänlig påminnelse: Faktura F-1042")
    assert f"https://app.fortknox.example/invoice-action/{row['action_token']}" in message.html
    assert message.attachments == [EmailAttachment(filename="Faktura F-1042.pdf", content=b"%PDF-1.7", content_type="application/pdf")]

  async def test_the_row_is_committed_before_the_provider_is_asked(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    landed: list[int] = []
    commit: Callable[[], Any] = world.session.commit

    async def count() -> None:
      landed.append(len(world.channel.sent))
      await commit()

    monkeypatch.setattr(world.session, "commit", count)
    await world.dispatch()
    assert landed == [0, 1]

  async def test_reads_the_archived_invoice_pdf_for_the_actor(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    async def archive(_session: AsyncSession, company_id: UUID, invoice_id: UUID, _log: Any, *, service_actor_user_id: UUID) -> ArchivedInvoicePdf:
      calls.append((company_id, invoice_id, service_actor_user_id))
      return ArchivedInvoicePdf(delivery_id="d", delivery_sent_at=None, document_id="doc", sha256_hash="a", filename="Faktura F-1042.pdf", content=b"%PDF")

    monkeypatch.setattr(reminders_dispatch, "load_archived_invoice_pdf", archive)
    assert (await world.dispatch(invoice_pdf=reminders_dispatch._archived_pdf))["status"] == "sent"
    assert calls == [(world.company, world.invoice, world.user)]
    assert world.channel.sent[0].attachments == [EmailAttachment(filename="Faktura F-1042.pdf", content=b"%PDF", content_type="application/pdf")]

  async def test_gives_each_send_attempt_its_own_idempotency_key(self, world: ReminderWorld) -> None:
    outcome = await world.dispatch()
    assert world.channel.sent[0].idempotency_key == f"reminder-{outcome['reminderId']}-1797505200000"

  @pytest.mark.parametrize("archive", ["none", "down", "refused statement"])
  async def test_sends_without_the_invoice_pdf_when_the_archive_has_none_or_cannot_give_it(self, world: ReminderWorld, archive: str) -> None:
    async def invoice_pdf(*_: Any) -> EmailAttachment | None:
      if archive == "down":
        raise RuntimeError("storage down")
      if archive == "refused statement":
        await world.run("SELECT 1 / 0")
      return None

    outcome = await world.dispatch(invoice_pdf=invoice_pdf)
    assert (outcome["status"], outcome["recorded"]) == ("sent", True)
    assert world.channel.sent[0].attachments == []

  async def test_asks_for_payment_by_its_send_date_plus_eight_days_in_the_final_reminder(self, world: ReminderWorld) -> None:
    await world.set("invoices", world.invoice, due_date=date(2026, 11, 2))
    await world.reminder(1, sent_at=datetime(2026, 11, 17, 9, tzinfo=UTC), provider_status="delivered")
    await world.reminder(2, sent_at=datetime(2026, 12, 2, 9, tzinfo=UTC), provider_status="delivered")
    assert (await world.dispatch(level=3))["status"] == "sent"
    assert "senast den 2026-12-25" in world.channel.sent[0].text

  @pytest.mark.parametrize(
    ("failure", "code", "unknown"),
    [
      (ReminderChannelError("EMAIL_SEND_THREW", outcome_unknown=True), "EMAIL_SEND_THREW", True),
      # A refusal is a known outcome, so the next decision may try again.
      (ReminderChannelError("EMAIL_SEND_FAILED", outcome_unknown=False), "EMAIL_SEND_FAILED", False),
      (RuntimeError("socket hang up"), "SEND_ERROR", True),
    ],
  )
  async def test_records_a_failed_send_and_whether_the_outcome_is_unknown(self, world: ReminderWorld, failure: Exception, code: str, unknown: bool) -> None:
    world.channel.failure = failure
    outcome = await world.dispatch()
    [row] = await world.reminders()
    assert outcome == {"status": "failed", "reminderId": row["id"], "code": code, "outcomeUnknown": unknown}
    assert (row["status"], row["error_code"], row["outcome_unknown"], row["sent_at"]) == ("failed", code, unknown, None)
    assert datetime.fromisoformat(row["failed_at"]) == NOW
    assert row["subject"].startswith("Vänlig påminnelse")

  async def test_a_mail_that_cannot_be_rendered_is_a_known_failure(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(**_: Any) -> None:
      raise ValueError("no template")

    monkeypatch.setattr(reminders_dispatch, "render_reminder_email", broken)
    outcome = await world.dispatch()
    assert (outcome["status"], outcome["code"], outcome["outcomeUnknown"]) == ("failed", "RENDER_ERROR", False)
    assert world.channel.sent == []

  async def test_says_so_when_a_sent_reminder_could_not_be_recorded_as_sent_and_keeps_the_provider_id(self, world: ReminderWorld) -> None:
    async with refuse(world.session, "invoice_reminders", "UPDATE OF status"):
      outcome = await world.dispatch()
    assert (outcome["status"], outcome["recorded"]) == ("sent", False)
    # The answer link in the mail opens on the provider id alone (reminder_answer).
    [row] = await world.reminders()
    assert (row["status"], row["provider"], row["provider_message_id"]) == ("reserved", "fake", "fake-1")

  async def test_reserves_nothing_when_a_read_the_mail_needs_fails_so_no_row_stops_the_ladder(self, world: ReminderWorld) -> None:
    async def sender(*_: Any) -> Any:
      await world.run("SELECT 1 / 0")

    with pytest.raises(Exception, match="division by zero"):
      await world.dispatch(sender=sender)
    # The session still serves the next invoice.
    assert await world.reminders() == []
    assert (await world.dispatch())["status"] == "sent"
