"""Port of src/lib/payments/orders/__tests__/outcome-notify.test.ts (11): the mail when the bank did not carry out a payment. Real
orders, claims (notification_log) and members over a recording mailer; the member addresses, whose owner has not landed, are read as
member-email.ts reads them."""

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.mailer import brand_sender
from api.mailer import service as mailer
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.models.user import User
from api.notifications import service as notifications
from api.tests.banking.conftest import refuse
from api.tests.banking.payment_order_seed import insert_signing
from api.tests.banking.payment_order_world import PaymentOrderWorld
from api.tests.fixtures.payment_orders import create_order, seed_supplier_invoice
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions.payments import order_outcome_notify
from api.transactions.payments.order_failed_payment_texts_sv import BANK_PAYMENTS_SV
from api.transactions.payments.order_outcome_notify import notify_failed_payments
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 10, 20, 10, 50, tzinfo=UTC)
MESSAGES = Path(__file__).parents[6] / "apps/web/src/messages/sv.json"


def test_the_swedish_texts_are_the_catalogs() -> None:
  catalog = json.loads(MESSAGES.read_text())["bank_payments"]
  in_use = {key for key in catalog if key.startswith("provider_") or key in ("failed_reason_rejected", "failed_reason_failed", "failed_reason_code")}
  assert {key: catalog[key] for key in in_use} == BANK_PAYMENTS_SV


async def member_emails(session: AsyncSession, company_id: UUID, user_ids: Sequence[UUID]) -> dict[str, str]:
  """resolveMemberEmails."""
  rows = await session.execute(
    text("""
      SELECT p.id, btrim(p.email) FROM profiles p JOIN company_members m ON m.user_id = p.id AND m.company_id = :c
       WHERE p.id = ANY(:ids) AND p.deleted_at IS NULL AND btrim(coalesce(p.email, '')) <> ''
    """),
    {"c": company_id, "ids": list(user_ids)},
  )
  return {str(id_): address for id_, address in rows.all()}


class Mailer:
  def __init__(self) -> None:
    self.configured, self.sent, self.answers = True, list[SendEmailOptions](), list[SendEmailResult]()

  def is_configured(self) -> bool:
    return self.configured

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.sent.append(options)
    return self.answers.pop(0) if self.answers else SendEmailResult(success=True, message_id="msg-1")

  def recipients(self) -> list[str]:
    return sorted(str(options.to).split("@")[0] for options in self.sent)


class World(PaymentOrderWorld):
  mailer: Mailer
  signing: UUID
  creator: UUID
  approver: UUID
  signer: UUID
  invoices = 0

  async def person(self, name: str) -> UUID:
    id_ = await insert_user(self.session)
    await insert_company_member(self.session, self.company, id_, "member")
    await self.session.execute(
      text("INSERT INTO profiles (id, email) VALUES (:id, :e) ON CONFLICT (id) DO UPDATE SET email = excluded.email"), {"id": id_, "e": f"{name}@example.se"}
    )
    return id_

  async def ended(self, number: str = "F-o1", *, actor: UUID | None = None, **columns: Any) -> UUID:
    """The production case (2026-10-20): a basket waiting for the second signer, rejected by the bank three days after the signing, found
    by the status sync."""
    await self.session.execute(text("UPDATE cash_accounts SET ledger_account = :l WHERE ledger_account = '1930'"), {"l": f"194{self.invoices}"})
    self.invoices += 1
    invoice = await seed_supplier_invoice(self.session, "12500", Seeded(company_id=self.company, user_id=self.creator, fiscal_period_id=uuid4()))
    order = (await create_order(self.session, invoice, "12500")).id
    await self.change("supplier_invoices", invoice.invoice_id, {"supplier_invoice_number": number})
    ended: dict[str, Any] = {
      "user_id": self.creator,
      "approved_by": self.creator,
      "submitted_by": self.creator,
      "batch_id": self.signing,
      "status": "rejected",
      "provider": "open_payments",
      "provider_payment_id": f"pay-{number}",
      "payee_name": "Derome Bygg AB",
      "requested_execution_date": date(2026, 10, 20),
      "provider_status_at": NOW - timedelta(minutes=5),
    }
    await self.change("payment_orders", order, {**ended, **columns})
    await self.session.execute(
      text("""
        INSERT INTO payment_order_events (company_id, payment_order_id, event_type, from_status, to_status, actor_user_id)
        VALUES (:c, :id, 'status_changed', 'awaiting_second_signer', :s, :u)
      """),
      {"c": self.company, "id": order, "s": columns.get("status", "rejected"), "u": actor},
    )
    return order

  async def run(self) -> dict[str, int]:
    @asynccontextmanager
    async def opened() -> AsyncIterator[AsyncSession]:
      yield self.session

    return await notify_failed_payments(opened, self.log, NOW)

  async def claims(self) -> dict[tuple[UUID, UUID], str]:
    rows = await self.session.execute(
      text("SELECT user_id, reference_id, delivery_status FROM notification_log WHERE notification_type = 'payment_failed' AND company_id = :c"),
      {"c": self.company},
    )
    return {(user_id, reference): status for user_id, reference, status in rows.all()}


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, company, user, uuid4(), monkeypatch)
  await session.execute(text("UPDATE companies SET name = 'Bygg & Co AB' WHERE id = :c"), {"c": company})
  world.creator, world.approver, world.signer = [await world.person(name) for name in ("creator", "approver", "signer")]
  world.signing = await insert_signing(session, company, world.creator, "awaiting_second_signer")
  await world.change("payment_order_batches", world.signing, {"signer_user_id": world.signer})
  world.mailer = Mailer()
  monkeypatch.setattr(mailer, "get_email_service", lambda: world.mailer)
  monkeypatch.setattr(brand_sender, "get_base_url_for_brand", lambda _brand: "https://app.accounted.se")
  fake_if_stubbed(monkeypatch, notifications, "resolve_member_emails", member_emails)
  return world


@pytest.mark.asyncio
class TestNotifyFailedPayments:
  async def test_mails_the_creator_and_the_signer_once_each_when_the_sync_finds_a_signed_payment_rejected_and_not_again(self, world: World) -> None:
    order = await world.ended()
    first = await world.run()
    assert world.mailer.recipients() == ["creator", "signer"]
    assert first == {"considered": 1, "mailed": 2, "notified": 2, "claimRefused": 0, "errors": 0}
    options = world.mailer.sent[0]
    assert options.subject == "Betalningen till Derome Bygg AB gick inte igenom"
    for part in ("Banken avvisade betalningen.", "faktura F-o1", "https://app.accounted.se/payments"):
      assert part in (options.text or "")
    # Claimed before the send, marked sent after it.
    assert await world.claims() == {(world.creator, order): "sent", (world.signer, order): "sent"}
    # One key per person and payments, so a provider that is asked twice sends once.
    keys = [sent.idempotency_key or "" for sent in world.mailer.sent]
    assert len(set(keys)) == 2
    assert all(key.startswith("payment_failed:") for key in keys)

    second = await world.run()
    assert (len(world.mailer.sent), second["mailed"]) == (2, 0)

  async def test_never_mails_twice_when_another_run_holds_the_claim_even_past_the_fast_path_read(self, world: World) -> None:
    order = await world.ended()
    people = order_outcome_notify._people_to_tell

    async def then_another_run_claims(session: AsyncSession, orders: Any) -> Any:
      found = await people(session, orders)
      for user_id in (world.creator, world.signer):
        assert await order_outcome_notify._claim_notice(session, world.company, user_id, order) == "won"
      return found

    world.monkeypatch.setattr(order_outcome_notify, "_people_to_tell", then_another_run_claims)
    result = await world.run()
    assert (world.mailer.sent, result["mailed"], result["claimRefused"]) == ([], 0, 0)

  async def test_leaves_out_the_person_who_was_on_screen_when_the_bank_answered_and_tells_the_others(self, world: World) -> None:
    await world.ended(status="failed", provider_error_code="FORMAT_ERROR", approved_by=world.approver, actor=world.signer)
    await world.run()
    assert world.mailer.recipients() == ["approver", "creator"]

  async def test_sends_nothing_when_the_only_person_behind_the_payment_saw_it_fail_in_the_dialog(self, world: World) -> None:
    await world.change("payment_order_batches", world.signing, {"signer_user_id": world.creator})
    await world.ended(status="failed", actor=world.creator)
    result = await world.run()
    assert (world.mailer.sent, await world.claims(), result["mailed"]) == ([], {}, 0)

  async def test_sends_one_mail_per_person_for_a_basket_the_bank_refused_as_a_whole(self, world: World) -> None:
    await world.change("payment_order_batches", world.signing, {"signer_user_id": world.creator})
    await world.ended()
    await world.ended("F-o2", payee_name="Ahlsell AB", amount=800)
    await world.run()
    [options] = world.mailer.sent
    assert options.subject == "2 betalningar från Bygg & Co AB gick inte igenom"
    body = options.text or ""
    # The same day: by payee.
    assert 0 < body.index("Ahlsell AB") < body.index("Derome Bygg AB")

  async def test_tells_only_active_members_with_an_address_who_have_not_switched_mail_off(self, world: World) -> None:
    await world.ended(approved_by=world.approver)
    await world.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": world.company, "u": world.signer})
    await world.session.execute(
      text("""
        INSERT INTO notification_settings (user_id, email_enabled) VALUES (:u, false)
        ON CONFLICT (user_id) DO UPDATE SET email_enabled = false
      """),
      {"u": world.approver},
    )
    await world.run()
    assert world.mailer.recipients() == ["creator"]

  async def test_sends_nothing_while_the_database_refuses_the_claim_and_counts_it(self, world: World) -> None:
    await world.ended()
    async with refuse(world.session, "notification_log", "INSERT", "violates check constraint", "23514"):
      result = await world.run()
    assert (world.mailer.sent, result["claimRefused"]) == ([], 2)

  async def test_removes_the_claims_of_a_mail_the_provider_refused_so_the_next_run_tries_again(self, world: World) -> None:
    await world.change("payment_order_batches", world.signing, {"signer_user_id": world.creator})
    order = await world.ended()
    world.mailer.answers = [SendEmailResult(success=False, error="invalid address", outcome_unknown=False)]
    await world.run()
    assert await world.claims() == {}
    await world.run()
    assert len(world.mailer.sent) == 2
    assert await world.claims() == {(world.creator, order): "sent"}

  async def test_keeps_the_claims_of_a_mail_that_may_have_gone_out_so_it_is_never_sent_twice(self, world: World) -> None:
    await world.change("payment_order_batches", world.signing, {"signer_user_id": world.creator})
    order = await world.ended()
    world.mailer.answers = [SendEmailResult(success=False, error="timeout")]
    await world.run()
    await world.run()
    assert len(world.mailer.sent) == 1
    assert await world.claims() == {(world.creator, order): "failed"}

  async def test_claims_nothing_without_a_mail_service_so_a_later_run_with_one_sends(self, world: World) -> None:
    world.mailer.configured = False
    await world.ended()
    await world.run()
    assert (world.mailer.sent, await world.claims()) == ([], {})

  async def test_reads_only_payments_that_ended_within_the_window(self, world: World) -> None:
    await world.ended(provider_status_at=NOW - timedelta(hours=24, seconds=1))
    await world.ended("F-o2", status="cancelled")
    assert (await world.run())["considered"] == 0
    await world.ended("F-o3", provider_status_at=NOW - timedelta(hours=24))
    assert (await world.run())["considered"] == 1

  async def test_counts_a_company_whose_mails_fail_and_never_raises(self, world: World) -> None:
    """Read off the source: the status sync's result stands."""

    async def broken(*_: Any) -> dict[str, str]:
      raise RuntimeError("boom")

    world.monkeypatch.setattr(notifications, "resolve_member_emails", broken)
    await world.ended()
    assert (await world.run())["errors"] == 1
    assert world.mailer.sent == []
