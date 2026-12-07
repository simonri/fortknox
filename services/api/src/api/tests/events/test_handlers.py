"""Ports of the handler tests of src/lib/events/handlers/__tests__: agent-feedback-relay-handler.test.ts,
company-deleted-bank-feed-handler.test.ts, forecast-realise-handler.test.ts, inbox-bank-match-handler.test.ts and
inbox-companion-handler.test.ts.

The reads run against real rows (users, companies, bank_connections). What the TS mocked of another module (the email
service, the bank feed's disconnect, the forecast matcher and the inbox operations) is replaced on its owner module, as
those are stubs until their owners land. The service-role client the TS handed on is the session here.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as operations
from api.events import bus as bus_module
from api.events.bus import EventBus
from api.events.consumers import subscribe_event_consumers
from api.events.handlers import agent_feedback_relay, company_deleted_bank_feed
from api.events.handlers.agent_feedback_relay import AGENT_FEEDBACK_RELAY_CONSUMER, compose_agent_feedback_mail
from api.events.handlers.arrival import (
  FORECAST_REALISE_CONSUMER,
  INBOX_BANK_MATCH_CONSUMER,
  INBOX_RECEIPT_FOLLOW_CONSUMER,
  follow_receipt_on_supplier_payment,
  propose_inbox_bank_matches,
  realise_forecast_rows_on_arrival,
)
from api.events.handlers.company_deleted_bank_feed import DELETED_COMPANY_BANK_FEEDS_CONSUMER, end_bank_feeds_of_deleted_company
from api.events.types import AgentFeedback, CompanyDeleted, SupplierInvoiceMatchConfirmed, TransactionSynced, event
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.reports import service as forecast
from api.settings import settings
from api.tests.events.conftest import Tenant, capture_log
from api.transactions import service as banking
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# ── agent.feedback: the relay to the support desk ───────────────────────────────────────────────────────────────


class Mailer:
  def __init__(self) -> None:
    self.sent: list[SendEmailOptions] = []
    self.configured = True
    self.result = SendEmailResult(success=True)

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.sent.append(options)
    return self.result

  def is_configured(self) -> bool:
    return self.configured


def feedback(tenant: Tenant | None = None, **over: Any) -> AgentFeedback:
  fields: dict[str, Any] = {
    "context": "Preview showed the wrong account.",
    "sentiment": "negative",
    "suggestion": "Show the lines before approval.",
    "tool_name": "gnubok_mark_invoice_as_paid",
    "skill_slug": None,
    "session_id": "sess-1",
    "actor_type": "api_key",
    "actor_id": "key-1",
    "actor_label": "Claude (Anthropic)",
    "user_id": str(tenant.user_id) if tenant else "11111111-1111-4111-8111-111111111111",
    "company_id": str(tenant.company_id) if tenant else "co-1",
  }
  return AgentFeedback(**(fields | over))


class Relay:
  """The relay subscribed on a bus of its own, with the mailer and the settings of the TS's beforeEach."""

  def __init__(self, session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.tenant = tenant
    self.mailer = Mailer()
    self.bus = EventBus()
    self.log = capture_log(monkeypatch, bus_module)
    monkeypatch.setattr(settings, "AGENT_FEEDBACK_RELAY", "true")
    monkeypatch.setattr(settings, "SUPPORT_RECIPIENT_EMAIL", "support@example.test")
    monkeypatch.setattr(agent_feedback_relay, "get_email_service", lambda: self.mailer)
    subscribe_event_consumers([AGENT_FEEDBACK_RELAY_CONSUMER], self.bus)

  async def emit(self, payload: AgentFeedback) -> None:
    await self.bus.emit(event(payload), session=self.session)


@pytest_asyncio.fixture
async def relay(session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch) -> Relay:
  await session.execute(text("UPDATE users SET email = 'owner@example.test' WHERE id = :id"), {"id": tenant.user_id})
  await session.execute(text("UPDATE companies SET name = 'Exempel AB' WHERE id = :id"), {"id": tenant.company_id})
  return Relay(session, tenant, monkeypatch)


class TestAgentFeedbackRelay:
  @pytest.mark.asyncio
  async def test_relays_an_agent_report_to_the_desk_in_the_support_form_format_replying_to_the_key_owner(self, relay: Relay) -> None:
    await relay.emit(feedback(relay.tenant))
    [mail] = relay.mailer.sent
    assert mail.to == "support@example.test"
    assert mail.reply_to == "owner@example.test"
    assert mail.subject == "[fortknox support] Din AI-agents rapport till Fortknox (Exempel AB)"
    assert mail.text is not None
    assert mail.text.startswith(
      f"Från: owner@example.test\nUser ID: {relay.tenant.user_id}\nÄmne: Din AI-agents rapport till Fortknox (Exempel AB)\nKälla: agent-feedback\n\n"
    )
    assert "Källa: agent-feedback\n\nSkickat " in mail.text
    assert " av kundens AI-agent (Claude (Anthropic)) via feedbackverktyget, inte skrivet av personen själv." in mail.text
    assert "Preview showed the wrong account." in mail.text
    assert "Förslag:\nShow the lines before approval." in mail.text
    assert "Klient: Claude (Anthropic) (api_key)" in mail.text

  @pytest.mark.asyncio
  async def test_sends_nothing_unless_the_relay_is_switched_on(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AGENT_FEEDBACK_RELAY", "")
    await relay.emit(feedback(relay.tenant))
    monkeypatch.setattr(settings, "AGENT_FEEDBACK_RELAY", "false")
    await relay.emit(feedback(relay.tenant))
    assert relay.mailer.sent == []

  @pytest.mark.asyncio
  async def test_needs_an_explicit_support_address(self, relay: Relay, monkeypatch: pytest.MonkeyPatch) -> None:
    # The branding default would mail a self-hoster's reports to the vendor.
    monkeypatch.setattr(settings, "SUPPORT_RECIPIENT_EMAIL", "")
    await relay.emit(feedback(relay.tenant))
    assert relay.mailer.sent == []

  @pytest.mark.asyncio
  async def test_relays_praise_only_when_it_carries_a_suggestion(self, relay: Relay) -> None:
    await relay.emit(feedback(relay.tenant, sentiment="positive", suggestion=None))
    assert relay.mailer.sent == []
    await relay.emit(feedback(relay.tenant, sentiment="positive", suggestion="Also show the VAT lines."))
    await relay.emit(feedback(relay.tenant, sentiment="neutral", suggestion=None))
    assert len(relay.mailer.sent) == 2

  @pytest.mark.asyncio
  async def test_leaves_the_chat_thumbs_up_down_as_telemetry(self, relay: Relay) -> None:
    await relay.emit(feedback(relay.tenant, actor_type="user", tool_name=None, suggestion=None))
    assert relay.mailer.sent == []

  @pytest.mark.asyncio
  async def test_sends_nothing_when_email_is_not_configured_or_the_reporter_has_no_address(self, relay: Relay, session: AsyncSession) -> None:
    relay.mailer.configured = False
    await relay.emit(feedback(relay.tenant))
    relay.mailer.configured = True
    await session.execute(text("UPDATE users SET email = NULL WHERE id = :id"), {"id": relay.tenant.user_id})
    await relay.emit(feedback(relay.tenant))
    assert relay.mailer.sent == []

  @pytest.mark.asyncio
  async def test_never_fails_the_feedback_call_when_the_lookup_or_the_send_fails(
    self, relay: Relay, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    failed = {"eventType": "agent.feedback", "handler": "agent-feedback-relay", "companyId": str(relay.tenant.company_id)}

    def last_error() -> dict[str, Any]:
      record = relay.log.at("error")[-1]
      assert record["msg"] == "handler failed"
      assert {k: record[k] for k in failed} == failed
      return record

    original = session.execute

    async def broken_users(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "FROM users" in str(statement):
        raise RuntimeError("auth unavailable")
      return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", broken_users)
    await relay.emit(feedback(relay.tenant))
    assert "reporter lookup failed: auth unavailable" in last_error()["err"]["message"]
    monkeypatch.setattr(session, "execute", original)

    relay.mailer.result = SendEmailResult(success=False, error="rate limited")
    await relay.emit(feedback(relay.tenant))
    assert "send failed: rate limited" in last_error()["err"]["message"]
    assert len(relay.log.at("error")) == 2


class TestComposeAgentFeedbackMail:
  def test_falls_back_to_the_company_id_keeps_the_skill_in_the_body_and_escapes_the_html_copy(self) -> None:
    mail = compose_agent_feedback_mail(
      feedback(tool_name=None, skill_slug="payroll-monthly", suggestion=None, context="a <b> tag"),
      email="owner@example.test",
      company_name=None,
    )
    assert mail["subject"] == "Din AI-agents rapport till Fortknox (co-1)"
    assert "Skill: payroll-monthly" in mail["text"]
    assert "Förslag:" not in mail["text"]
    assert "a &lt;b&gt; tag" in mail["html"]

  def test_dates_the_report_as_sv_se_does_in_stockholm(self) -> None:
    # toLocaleDateString('sv-SE', {timeZone: 'Europe/Stockholm', day: 'numeric', month: 'long'}), across midnight UTC.
    mail = compose_agent_feedback_mail(feedback(), email="o@example.test", company_name="X", now=datetime(2026, 11, 30, 23, 30, tzinfo=UTC))
    assert "\n\nSkickat 1 december av kundens AI-agent" in mail["text"]


# ── company.deleted: the bank feeds of the deleted company ──────────────────────────────────────────────────────


class Disconnects:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[Any, str, str, str]] = []
    self.answers: list[Any] = []
    monkeypatch.setattr(banking, "disconnect_bank_feed_connection", self)

  async def __call__(self, session: Any, company_id: str, user_id: str, connection_id: str) -> dict[str, Any]:
    self.calls.append((session, company_id, user_id, connection_id))
    if self.answers:
      answer = self.answers.pop(0)
      if isinstance(answer, Exception):
        raise answer
      return answer
    return {"ok": True, "data": {"connection_id": connection_id}}

  def ids(self) -> list[str]:
    return [call[3] for call in self.calls]


async def connection(session: AsyncSession, tenant: Tenant, *, aggregator: str = "open_payments", status: str = "active") -> str:
  connection_id = uuid4()
  await session.execute(
    text("INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, aggregator, bic) VALUES (:id, :u, :c, 'Testbanken', :s, :a, :bic)"),
    {
      "id": connection_id,
      "u": tenant.user_id,
      "c": tenant.company_id,
      "s": status,
      "a": aggregator,
      "bic": "ESSESESS" if aggregator == "open_payments" else None,
    },
  )
  return str(connection_id)


async def archive(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :id"), {"id": company_id})


def deleted(tenant: Tenant) -> CompanyDeleted:
  return CompanyDeleted(company_id=tenant.company_id, user_id=tenant.user_id, archived_at="2026-11-13T10:00:00.000Z")


@pytest.fixture
def disconnects(monkeypatch: pytest.MonkeyPatch) -> Disconnects:
  return Disconnects(monkeypatch)


class TestCompanyDeletedBankFeeds:
  @pytest.mark.asyncio
  async def test_disconnects_each_open_payments_connection_still_holding_a_consent_as_the_owner_who_deleted(
    self, session: AsyncSession, tenant: Tenant, disconnects: Disconnects
  ) -> None:
    await archive(session, tenant.company_id)
    first = await connection(session, tenant)
    second = await connection(session, tenant, status="expired")
    await connection(session, tenant, status="revoked")

    await end_bank_feeds_of_deleted_company(deleted(tenant), session)

    assert sorted(disconnects.ids()) == sorted([first, second])
    assert disconnects.calls[0][:3] == (session, str(tenant.company_id), str(tenant.user_id))
    assert banking.OPEN_PAYMENTS_AGGREGATOR == "open_payments"

  @pytest.mark.asyncio
  async def test_reads_only_open_payments_rows_so_an_enable_banking_connection_is_never_disconnected_here(
    self, session: AsyncSession, tenant: Tenant, disconnects: Disconnects
  ) -> None:
    await archive(session, tenant.company_id)
    await connection(session, tenant, aggregator="enable_banking")
    await end_bank_feeds_of_deleted_company(deleted(tenant), session)
    assert disconnects.calls == []

  @pytest.mark.asyncio
  async def test_does_nothing_for_a_company_without_bank_connections(self, session: AsyncSession, tenant: Tenant, disconnects: Disconnects) -> None:
    await archive(session, tenant.company_id)
    await end_bank_feeds_of_deleted_company(deleted(tenant), session)
    assert disconnects.calls == []

  @pytest.mark.asyncio
  async def test_leaves_a_company_that_is_not_archived_alone(
    self, session: AsyncSession, tenant: Tenant, disconnects: Disconnects, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await connection(session, tenant)
    log = capture_log(monkeypatch, company_deleted_bank_feed)
    await end_bank_feeds_of_deleted_company(deleted(tenant), session)
    assert disconnects.calls == []
    assert log.messages("warn") == ["company.deleted for a company that is not archived; its bank connections were left as they are"]

  @pytest.mark.asyncio
  async def test_logs_a_read_failure_and_does_not_raise(
    self, session: AsyncSession, tenant: Tenant, disconnects: Disconnects, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await archive(session, tenant.company_id)
    await connection(session, tenant)
    log = capture_log(monkeypatch, company_deleted_bank_feed)
    original = session.execute

    async def broken(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "FROM bank_connections" in str(statement):
        raise RuntimeError("connection reset")
      return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", broken)
    await end_bank_feeds_of_deleted_company(deleted(tenant), session)
    assert disconnects.calls == []
    assert log.messages("error") == ["bank connections of the deleted company not read; none was disconnected"]

  @pytest.mark.asyncio
  async def test_asks_once_more_after_a_failed_disconnect_then_goes_on_to_the_next_connection_and_never_raises(
    self, session: AsyncSession, tenant: Tenant, disconnects: Disconnects, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await archive(session, tenant.company_id)
    ids = sorted([await connection(session, tenant) for _ in range(3)])
    original = session.execute

    async def in_order(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "FROM bank_connections" in str(statement):
        statement = text(str(statement) + " ORDER BY id")
      return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", in_order)
    disconnects.answers = [
      # The first: refused once (a sync changed the configuration in between), then disconnected.
      {"ok": False, "code": "BANK_CONFIGURATION_CHANGED"},
      {"ok": True, "data": {"connection_id": ids[0]}},
      # The second: raises both times; logged, and the third still runs.
      RuntimeError("connection reset"),
      RuntimeError("connection reset"),
    ]
    log = capture_log(monkeypatch, company_deleted_bank_feed)

    await end_bank_feeds_of_deleted_company(deleted(tenant), session)

    assert disconnects.ids() == [ids[0], ids[0], ids[1], ids[1], ids[2]]
    assert log.messages("error") == ["bank connection of the deleted company not disconnected"]

  @pytest.mark.asyncio
  async def test_does_not_ask_again_for_a_connection_that_is_already_gone(self, session: AsyncSession, tenant: Tenant, disconnects: Disconnects) -> None:
    await archive(session, tenant.company_id)
    await connection(session, tenant)
    disconnects.answers = [{"ok": False, "code": "NOT_FOUND"}]
    await end_bank_feeds_of_deleted_company(deleted(tenant), session)
    assert len(disconnects.calls) == 1

  @pytest.mark.asyncio
  async def test_runs_when_the_delete_route_emits_company_deleted_as_the_bank_feeds_consumer(
    self, session: AsyncSession, tenant: Tenant, disconnects: Disconnects
  ) -> None:
    assert (DELETED_COMPANY_BANK_FEEDS_CONSUMER.id, DELETED_COMPANY_BANK_FEEDS_CONSUMER.owner) == ("deleted-company-bank-feeds", "bank-feed")
    assert DELETED_COMPANY_BANK_FEEDS_CONSUMER.event_types == ("company.deleted",)
    bus = EventBus()
    subscribe_event_consumers([DELETED_COMPANY_BANK_FEEDS_CONSUMER], bus)
    await archive(session, tenant.company_id)
    only = await connection(session, tenant)
    await bus.emit(event(deleted(tenant)), session=session)
    assert disconnects.ids() == [only]


# ── transaction.synced and supplier_invoice.match_confirmed: the arrival consumers ──────────────────────────────


class Recorder:
  def __init__(self, result: Any = None) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.result = result
    self.error: Exception | None = None

  async def __call__(self, *args: Any) -> Any:
    self.calls.append(args)
    if self.error is not None:
      raise self.error
    return self.result


def synced(transactions: list[dict[str, Any]], company_id: str = "co-1") -> TransactionSynced:
  return TransactionSynced(transactions=transactions, user_id="user-1", company_id=company_id)


class TestForecastRealiseHandler:
  @pytest.mark.asyncio
  async def test_hands_the_arrived_bank_rows_to_the_matcher_on_the_session_for_the_company(self, monkeypatch: pytest.MonkeyPatch) -> None:
    realise = Recorder({"checked": 0, "realised": 0})
    monkeypatch.setattr(forecast, "realise_forecast_rows", realise)
    rows = [{"id": "tx-1", "amount": 48000, "date": "2026-11-18", "company_id": "co-1"}]
    marker = object()
    await realise_forecast_rows_on_arrival(synced(rows), marker)  # type: ignore[arg-type]
    assert realise.calls == [(marker, "co-1", rows)]

  @pytest.mark.asyncio
  async def test_does_nothing_for_an_empty_sync_or_one_without_a_company(self, monkeypatch: pytest.MonkeyPatch) -> None:
    realise = Recorder()
    monkeypatch.setattr(forecast, "realise_forecast_rows", realise)
    await realise_forecast_rows_on_arrival(synced([]), None)
    await realise_forecast_rows_on_arrival(synced([{"id": "tx-1"}], ""), None)
    assert realise.calls == []

  @pytest.mark.asyncio
  async def test_lets_a_failure_through_so_the_bus_logs_it_and_an_outbox_delivery_retries(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    realise = Recorder()
    realise.error = RuntimeError("forecast row update failed: boom")
    monkeypatch.setattr(forecast, "realise_forecast_rows", realise)
    with pytest.raises(RuntimeError, match="boom"):
      await realise_forecast_rows_on_arrival(synced([{"id": "tx-1"}]), session)

  def test_is_subscribed_to_transaction_synced_after_the_inbox_match_owned_by_the_ledger(self) -> None:
    from api.events.bus import event_bus, handler_name
    from api.events.registry import register_all

    register_all()
    assert (FORECAST_REALISE_CONSUMER.owner, FORECAST_REALISE_CONSUMER.event_types) == ("ledger", ("transaction.synced",))
    assert [handler_name(h) for h in event_bus.handlers_for("transaction.synced")] == ["event-log", "inbox-bank-match", "forecast-realise"]


class TestInboxBankMatchHandler:
  @pytest.mark.asyncio
  async def test_offers_the_arrived_bank_rows_to_the_companys_open_inbox_items_on_the_session(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    propose = Recorder()
    monkeypatch.setattr(operations, "propose_bank_matches_for_arrived_rows", propose)
    bus = EventBus()
    subscribe_event_consumers([INBOX_BANK_MATCH_CONSUMER], bus)
    rows = [{"id": "tx-1", "amount": -1250, "company_id": "co-1"}]
    await bus.emit(event(synced(rows)), session=session)
    assert propose.calls == [(session, "co-1", rows)]

  @pytest.mark.asyncio
  async def test_does_nothing_for_an_empty_sync(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    propose = Recorder()
    monkeypatch.setattr(operations, "propose_bank_matches_for_arrived_rows", propose)
    bus = EventBus()
    subscribe_event_consumers([INBOX_BANK_MATCH_CONSUMER], bus)
    await bus.emit(event(synced([])), session=session)
    assert propose.calls == []


def confirmed(company_id: str = "co-1", invoice: dict[str, Any] | None = None) -> SupplierInvoiceMatchConfirmed:
  return SupplierInvoiceMatchConfirmed(
    supplier_invoice=invoice if invoice is not None else {"id": "si-1"}, transaction={"id": "tx-1"}, user_id="user-1", company_id=company_id
  )


class TestInboxCompanionHandler:
  @pytest.mark.asyncio
  async def test_a_settled_supplier_invoice_brings_its_inbox_receipt_along_in_the_company(self, monkeypatch: pytest.MonkeyPatch) -> None:
    follow = Recorder([])
    monkeypatch.setattr(operations, "follow_receipts_of_supplier_invoice", follow)
    marker = object()
    await follow_receipt_on_supplier_payment(confirmed(), marker)  # type: ignore[arg-type]
    assert follow.calls == [(marker, "co-1", "user-1", "si-1")]
    assert INBOX_RECEIPT_FOLLOW_CONSUMER.event_types == ("supplier_invoice.match_confirmed",)

  @pytest.mark.asyncio
  async def test_an_item_whose_follow_crashed_fails_the_delivery_a_refusal_does_not(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    follow = Recorder(
      [{"status": "failed", "code": "INBOX_COMPANION_NOT_PAIRED"}, {"status": "completed", "journal_entry_id": "je-1", "transaction_id": "tx-1"}]
    )
    monkeypatch.setattr(operations, "follow_receipts_of_supplier_invoice", follow)
    await follow_receipt_on_supplier_payment(confirmed(), session)
    follow.result = [{"status": "failed", "code": "UNKNOWN_ERROR"}]
    with pytest.raises(RuntimeError, match=r"1 receipt follow\(s\) could not run"):
      await follow_receipt_on_supplier_payment(confirmed(), session)

  @pytest.mark.asyncio
  async def test_does_nothing_without_a_company_or_an_invoice(self, monkeypatch: pytest.MonkeyPatch) -> None:
    follow = Recorder([])
    monkeypatch.setattr(operations, "follow_receipts_of_supplier_invoice", follow)
    await follow_receipt_on_supplier_payment(confirmed(company_id=""), None)
    await follow_receipt_on_supplier_payment(confirmed(invoice={}), None)
    assert follow.calls == []


class OwnSession:
  """api.worker.AsyncSessionMaker for an emit without a session: records each session it opens and its commits."""

  def __init__(self) -> None:
    self.opened: list[OwnSession] = []
    self.commits = 0

  def __call__(self) -> "OwnSession":
    self.opened.append(self)
    return self

  async def __aenter__(self) -> "OwnSession":
    return self

  async def __aexit__(self, *exc: object) -> None:
    return None

  async def commit(self) -> None:
    self.commits += 1


class TestArrivalHandlersWithoutASession:
  @pytest.fixture
  def maker(self, monkeypatch: pytest.MonkeyPatch) -> OwnSession:
    import api.worker

    own = OwnSession()
    monkeypatch.setattr(api.worker, "AsyncSessionMaker", own)
    return own

  @pytest.mark.asyncio
  async def test_each_arrival_handler_opens_and_commits_a_session_of_its_own(self, maker: OwnSession, monkeypatch: pytest.MonkeyPatch) -> None:
    realise, propose, follow = Recorder({"checked": 0, "realised": 0}), Recorder(), Recorder([])
    monkeypatch.setattr(forecast, "realise_forecast_rows", realise)
    monkeypatch.setattr(operations, "propose_bank_matches_for_arrived_rows", propose)
    monkeypatch.setattr(operations, "follow_receipts_of_supplier_invoice", follow)
    rows = [{"id": "tx-1"}]
    await realise_forecast_rows_on_arrival(synced(rows), None)
    await propose_inbox_bank_matches(synced(rows), None)
    await follow_receipt_on_supplier_payment(confirmed(), None)
    assert realise.calls == [(maker, "co-1", rows)]
    assert propose.calls == [(maker, "co-1", rows)]
    assert follow.calls == [(maker, "co-1", "user-1", "si-1")]
    assert (len(maker.opened), maker.commits) == (3, 3)

  @pytest.mark.asyncio
  async def test_a_failed_owner_call_commits_nothing(self, maker: OwnSession, monkeypatch: pytest.MonkeyPatch) -> None:
    realise = Recorder()
    realise.error = RuntimeError("boom")
    monkeypatch.setattr(forecast, "realise_forecast_rows", realise)
    with pytest.raises(RuntimeError, match="boom"):
      await realise_forecast_rows_on_arrival(synced([{"id": "tx-1"}]), None)
    assert maker.commits == 0

  @pytest.mark.asyncio
  async def test_an_emitter_session_is_used_as_it_is(self, maker: OwnSession, monkeypatch: pytest.MonkeyPatch) -> None:
    propose = Recorder()
    monkeypatch.setattr(operations, "propose_bank_matches_for_arrived_rows", propose)
    marker = object()
    await propose_inbox_bank_matches(synced([{"id": "tx-1"}]), marker)  # type: ignore[arg-type]
    assert propose.calls == [(marker, "co-1", [{"id": "tx-1"}])]
    assert maker.opened == []


def test_subscribe_event_consumers_names_each_subscription_after_its_consumer_in_list_order() -> None:
  bus = EventBus()
  unsubscribe = subscribe_event_consumers([INBOX_BANK_MATCH_CONSUMER, FORECAST_REALISE_CONSUMER], bus)
  assert [h.__name__ for h in bus.handlers_for("transaction.synced")] == ["inbox-bank-match", "forecast-realise"]
  assert len(unsubscribe) == 2
  for off in unsubscribe:
    off()
  assert bus.handlers_for("transaction.synced") == []
