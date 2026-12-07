"""Ports of src/lib/webhooks/__tests__/fan-out-outbox.test.ts, minimise-payload.test.ts, dimension-value-delivery.test.ts
and question-event-delivery.test.ts: the webhook fan-out (api.webhooks.handler) inline and from the event outbox, the
one outbound projection (minimise_payload), and the dimension value and question list events as public events.

The TS stubbed the service-role client; here webhooks and deliveries are real rows, so the outbox rerun is turned into
a no-op by the real unique key (webhook_id, outbox_id). A failed lookup or insert is a real Postgres error raised in the
statement's savepoint.

The dimension value and question list cases emit the event their door emits (lib/dimensions/value-events.ts,
ledger.api.09; lib/questions, agent.api.25) straight onto the bus: what this module owns is what happens from the emit
on. The doors' own tests pin what they emit.
"""

import copy
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.zod import safe_parse
from api.events.bus import EventBus
from api.events.consumers import OutboxDeliveryContext
from api.events.handlers.event_log import register_event_log_handler
from api.events.types import (
  CompanyQuestionAnswered,
  CompanyQuestionClosed,
  CompanyQuestionFiled,
  CompanyQuestionPrepared,
  CompanyQuestionReopened,
  DimensionValueRenamed,
  EventPayload,
  event,
)
from api.tests.events.conftest import Tenant, capture_log, insert_webhook
from api.webhooks import dispatch_kick, handler
from api.webhooks.handler import STRIPPED_PAYLOAD_KEYS, WebhookFanOutError, fan_out_event, minimise_payload
from api.webhooks.public_events import PUBLIC_WEBHOOK_EVENTS, SCOPED_EVENT_FAMILIES, is_event_of_family
from api.webhooks.subscription_event_types import WebhookEventTypeListSchema
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def kicks(monkeypatch: pytest.MonkeyPatch) -> list[None]:
  recorded: list[None] = []
  monkeypatch.setattr(dispatch_kick, "kick_webhook_dispatch", lambda: recorded.append(None))
  return recorded


async def deliveries(session: AsyncSession, company_id: UUID) -> list[Any]:
  return (
    await session.execute(
      text("SELECT webhook_id, company_id, event_type, payload, outbox_id FROM webhook_deliveries WHERE company_id = :c ORDER BY webhook_id"),
      {"c": company_id},
    )
  ).all()


def fail_on(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, marker: str, code: str, message: str) -> None:
  """Make the next statement containing `marker` fail with a real Postgres error of that SQLSTATE and message."""
  original = session.execute

  async def execute(statement: Any, params: Any = None, **kw: Any) -> Any:
    if marker in str(statement):
      await original(text(f"DO $$ BEGIN RAISE EXCEPTION '{message}' USING ERRCODE = '{code}'; END $$"))
    return await original(statement, params, **kw)

  monkeypatch.setattr(session, "execute", execute)


def invoice_sent_payload(company_id: UUID) -> dict[str, Any]:
  return {"companyId": str(company_id), "userId": "user-1", "invoice": {"id": "inv-1", "user_id": "user-1"}}


async def two_webhooks(session: AsyncSession, company_id: UUID) -> list[UUID]:
  return sorted([await insert_webhook(session, company_id, event_type="invoice.sent") for _ in range(2)])


# ── fan-out-outbox.test.ts ───────────────────────────────────────────────────────────────────────────────────────


class TestFanOutInline:
  @pytest.mark.asyncio
  async def test_inserts_one_row_per_matching_webhook_without_an_outbox_id_then_kicks_the_dispatch(
    self, session: AsyncSession, tenant: Tenant, kicks: list[None]
  ) -> None:
    hooks = await two_webhooks(session, tenant.company_id)

    await fan_out_event("invoice.sent", invoice_sent_payload(tenant.company_id), session=session)

    rows = await deliveries(session, tenant.company_id)
    assert [(r.webhook_id, r.company_id, r.event_type) for r in rows] == [(h, tenant.company_id, "invoice.sent") for h in hooks]
    assert all(r.outbox_id is None for r in rows)
    # Minimised: the actor ids are gone at any depth.
    assert rows[0].payload == {"companyId": str(tenant.company_id), "invoice": {"id": "inv-1"}}
    assert len(kicks) == 1

  @pytest.mark.asyncio
  async def test_never_raises_a_failed_lookup_or_insert_is_logged_and_swallowed(
    self, session: AsyncSession, tenant: Tenant, kicks: list[None], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await two_webhooks(session, tenant.company_id)
    logs = capture_log(monkeypatch, handler)

    with monkeypatch.context() as patch:
      fail_on(patch, session, "FROM webhooks", "57014", "timeout")
      await fan_out_event("invoice.sent", invoice_sent_payload(tenant.company_id), session=session)
    assert "webhook lookup failed" in logs.messages("error")

    with monkeypatch.context() as patch:
      fail_on(patch, session, "INSERT INTO webhook_deliveries", "23505", "duplicate")
      await fan_out_event("invoice.sent", invoice_sent_payload(tenant.company_id), session=session)
    assert "webhook_deliveries insert failed" in logs.messages("error")
    assert kicks == []
    assert await deliveries(session, tenant.company_id) == []


class TestFanOutFromTheOutbox:
  @pytest.mark.asyncio
  async def test_runs_on_the_dispatcher_session_and_writes_every_row_keyed_by_the_outbox_id(
    self, session: AsyncSession, tenant: Tenant, kicks: list[None]
  ) -> None:
    hooks = await two_webhooks(session, tenant.company_id)

    # No emitter session: the outbox delivery's own session is the one written on.
    await fan_out_event("invoice.sent", invoice_sent_payload(tenant.company_id), outbox=OutboxDeliveryContext(outbox_id=9001, attempt=1, session=session))

    rows = await deliveries(session, tenant.company_id)
    assert [(r.webhook_id, r.outbox_id) for r in rows] == [(h, 9001) for h in hooks]
    assert len(kicks) == 1

  @pytest.mark.asyncio
  async def test_a_rerun_of_the_same_delivery_writes_the_same_keys_so_the_unique_key_makes_it_a_no_op(
    self, session: AsyncSession, tenant: Tenant, kicks: list[None]
  ) -> None:
    hooks = await two_webhooks(session, tenant.company_id)

    await fan_out_event("invoice.sent", invoice_sent_payload(tenant.company_id), outbox=OutboxDeliveryContext(outbox_id=77, attempt=1, session=session))
    await fan_out_event("invoice.sent", invoice_sent_payload(tenant.company_id), outbox=OutboxDeliveryContext(outbox_id=77, attempt=2, session=session))

    rows = await deliveries(session, tenant.company_id)
    assert [f"{r.webhook_id}:{r.outbox_id}" for r in rows] == [f"{h}:77" for h in hooks]

  @pytest.mark.asyncio
  async def test_raises_when_the_lookup_fails_so_the_outbox_retries_the_delivery(
    self, session: AsyncSession, tenant: Tenant, kicks: list[None], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await two_webhooks(session, tenant.company_id)
    with monkeypatch.context() as patch, pytest.raises(WebhookFanOutError):
      fail_on(patch, session, "FROM webhooks", "57014", "canceling statement")
      await fan_out_event("invoice.sent", invoice_sent_payload(tenant.company_id), outbox=OutboxDeliveryContext(outbox_id=1, attempt=1, session=session))
    assert await deliveries(session, tenant.company_id) == []

  @pytest.mark.asyncio
  async def test_raises_when_the_insert_fails_so_the_outbox_retries_the_delivery(
    self, session: AsyncSession, tenant: Tenant, kicks: list[None], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await two_webhooks(session, tenant.company_id)
    fail_on(monkeypatch, session, "INSERT INTO webhook_deliveries", "40P01", "deadlock detected")

    with pytest.raises(WebhookFanOutError) as raised:
      await fan_out_event("invoice.sent", invoice_sent_payload(tenant.company_id), outbox=OutboxDeliveryContext(outbox_id=1, attempt=1, session=session))
    assert raised.value.code == "40P01"
    assert str(raised.value) == "webhook fanout insert failed: deadlock detected (40P01)"
    assert kicks == []

  @pytest.mark.asyncio
  async def test_finishes_without_a_write_when_no_webhook_matches(self, session: AsyncSession, tenant: Tenant, kicks: list[None]) -> None:
    await fan_out_event("invoice.sent", invoice_sent_payload(tenant.company_id), outbox=OutboxDeliveryContext(outbox_id=1, attempt=1, session=session))
    assert await deliveries(session, tenant.company_id) == []
    assert kicks == []

  @pytest.mark.asyncio
  async def test_logs_and_finishes_an_event_without_a_company_no_retry_could_give_it_one(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    logs = capture_log(monkeypatch, handler)
    statements: list[str] = []
    original = session.execute

    async def execute(statement: Any, params: Any = None, **kw: Any) -> Any:
      statements.append(str(statement))
      return await original(statement, params, **kw)

    monkeypatch.setattr(session, "execute", execute)
    await fan_out_event("invoice.sent", {"userId": "u1"}, outbox=OutboxDeliveryContext(outbox_id=1, attempt=1, session=session))
    assert statements == []
    [record] = logs.at("error")
    assert record["msg"] == "event missing companyId: webhook fanout skipped"
    assert record["eventType"] == "invoice.sent" and "err" in record


# ── minimise-payload.test.ts ─────────────────────────────────────────────────────────────────────────────────────


def invoice_created_payload() -> dict[str, Any]:
  customer = {
    "id": "cust-1",
    "user_id": "user-1",
    "name": "Anna Andersson",
    "customer_type": "individual",
    "org_number": None,
    "personal_number": "19800101-1234",
    "email": "anna@example.com",
  }
  invoice = {
    "id": "inv-1",
    "user_id": "user-1",
    "customer_id": "cust-1",
    "invoice_number": "1001",
    "total": 11000,
    "deduction_total": 5000,
    "deduction_personnummer_encrypted": "v1:iv:ciphertext:tag",
    "deduction_personnummer_last4": "1234",
    "customer": customer,
    "items": [
      {"id": "item-1", "invoice_id": "inv-1", "description": "Städning", "quantity": 1, "unit_price": 10000, "line_total": 10000},
      {"id": "item-2", "invoice_id": "inv-1", "description": "Fönsterputs", "quantity": 2, "unit_price": 500, "line_total": 1000},
    ],
  }
  return {"invoice": invoice, "userId": "user-1", "companyId": "company-1"}


STRIPPED = {
  "userId",
  "user_id",
  "personal_number",
  "personnummer",
  "deduction_personnummer_encrypted",
  "deduction_personnummer_last4",
  "personnummer_encrypted",
  "personnummer_last4",
  "keepLearnedTemplates",
}


def stripped_keys_anywhere(value: Any, path: str = "$") -> list[str]:
  if isinstance(value, list):
    return [hit for i, item in enumerate(value) for hit in stripped_keys_anywhere(item, f"{path}[{i}]")]
  if not isinstance(value, dict):
    return []
  return [hit for k, v in value.items() for hit in ([f"{path}.{k}"] if k in STRIPPED else []) + stripped_keys_anywhere(v, f"{path}.{k}")]


class TestMinimisePayload:
  def test_the_stripped_keys_are_the_ts_list(self) -> None:
    assert STRIPPED_PAYLOAD_KEYS == STRIPPED

  def test_drops_personnummer_and_actor_fields_at_any_depth_of_a_full_invoice_created_payload(self) -> None:
    payload = invoice_created_payload()
    # Guard the fixture: the fields really are there before the projection.
    assert set(stripped_keys_anywhere(payload)) >= {
      "$.userId",
      "$.invoice.user_id",
      "$.invoice.deduction_personnummer_encrypted",
      "$.invoice.deduction_personnummer_last4",
      "$.invoice.customer.user_id",
      "$.invoice.customer.personal_number",
    }
    assert stripped_keys_anywhere(minimise_payload(payload)) == []

  def test_keeps_everything_else_including_the_tenant_scope_the_rows_and_the_items(self) -> None:
    payload = invoice_created_payload()
    minimised = minimise_payload(payload)
    assert minimised["companyId"] == "company-1"
    assert minimised["invoice"]["id"] == "inv-1"
    assert minimised["invoice"]["deduction_total"] == 5000
    assert minimised["invoice"]["customer"]["id"] == "cust-1"
    assert minimised["invoice"]["customer"]["org_number"] == payload["invoice"]["customer"]["org_number"]
    assert len(minimised["invoice"]["items"]) == 2
    assert minimised["invoice"]["items"][1] == payload["invoice"]["items"][1]

  def test_does_not_mutate_the_in_process_payload_other_event_handlers_still_read(self) -> None:
    payload = invoice_created_payload()
    before = copy.deepcopy(payload)
    minimise_payload(payload)
    assert payload == before
    assert payload["userId"] == "user-1"
    assert payload["invoice"]["deduction_personnummer_encrypted"] == "v1:iv:ciphertext:tag"
    assert payload["invoice"]["customer"]["personal_number"] == "19800101-1234"

  def test_is_idempotent_on_an_already_minimised_payload_the_retry_path_re_runs_it(self) -> None:
    once = minimise_payload(invoice_created_payload())
    assert minimise_payload(once) == once

  def test_drops_the_in_process_keep_learned_templates_instruction_from_journal_entry_corrected(self) -> None:
    out = minimise_payload({"original": {"id": "je-1"}, "corrected": {"id": "je-2"}, "companyId": "company-1", "keepLearnedTemplates": True})
    assert out == {"original": {"id": "je-1"}, "corrected": {"id": "je-2"}, "companyId": "company-1"}

  def test_leaves_null_primitives_and_arrays_of_primitives_alone(self) -> None:
    out = minimise_payload({"companyId": "c", "entryIds": ["a", "b"], "note": None, "amount": 12.5, "personnummer": "19800101-1234"})
    assert out == {"companyId": "c", "entryIds": ["a", "b"], "note": None, "amount": 12.5}


# ── dimension-value-delivery.test.ts ─────────────────────────────────────────────────────────────────────────────

DIMENSION_TYPES = ("dimension_value.created", "dimension_value.renamed", "dimension_value.archived", "dimension_value.unarchived")


def webhook_bus(monkeypatch: pytest.MonkeyPatch, *, event_log: bool = False) -> EventBus:
  """A bus with the catalogue's consumers subscribed in dispatch order: event-log (when asked) then webhooks."""
  bus = EventBus()
  if event_log:
    register_event_log_handler(bus)
  monkeypatch.setattr(handler, "_registered", [])
  handler.register_webhook_handler(bus)
  return bus


class TestDimensionValueWebhooks:
  def test_are_public_subscribable_event_types(self) -> None:
    for event_type in DIMENSION_TYPES:
      assert event_type in PUBLIC_WEBHOOK_EVENTS

  @pytest.mark.asyncio
  async def test_a_rename_reaches_the_subscribed_webhook_with_the_value_its_dimension_and_the_old_name_never_the_actor(
    self, session: AsyncSession, tenant: Tenant, kicks: list[None], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    subscribed = await insert_webhook(session, tenant.company_id, event_type="dimension_value.renamed")
    # Subscribed to the other dimension events only: the lookup asks for webhooks subscribed to this very type.
    await insert_webhook(session, tenant.company_id, event_type="dimension_value.created", event_types=["dimension_value.created", "dimension_value.archived"])
    bus = webhook_bus(monkeypatch)

    await bus.emit(
      event(
        DimensionValueRenamed(
          dimension_value={
            "id": "val-1",
            "dimension_id": "dim-6",
            "sie_dim_no": 6,
            "dimension_name": "Projekt",
            "code": "P1042",
            "name": "Villa Almgren tak och fasad",
            "is_active": True,
            "start_date": None,
            "end_date": None,
          },
          previous_name="Villa Almgren tak",
          user_id=str(tenant.user_id),
          company_id=str(tenant.company_id),
        )
      ),
      session=session,
    )

    [row] = await deliveries(session, tenant.company_id)
    assert (row.webhook_id, row.company_id, row.event_type) == (subscribed, tenant.company_id, "dimension_value.renamed")
    assert row.payload == {
      "dimensionValue": {
        "id": "val-1",
        "dimension_id": "dim-6",
        "sie_dim_no": 6,
        "dimension_name": "Projekt",
        "code": "P1042",
        "name": "Villa Almgren tak och fasad",
        "is_active": True,
        "start_date": None,
        "end_date": None,
      },
      "previousName": "Villa Almgren tak",
      "companyId": str(tenant.company_id),
    }
    assert len(kicks) == 1


# ── question-event-delivery.test.ts ──────────────────────────────────────────────────────────────────────────────

QUESTION_ID = "e0000000-0000-4000-8000-000000000001"
OPERATION_ID = "0b000000-0000-4000-8000-000000000001"
FILED_AT = "2026-11-19T08:00:00.000Z"
ENDED_AT = "2026-11-19T09:00:00.000Z"

QUESTION_TYPES = (
  "company_question.filed",
  "company_question.answered",
  "company_question.closed",
  "company_question.reopened",
  "company_question.prepared",
)

QUESTION_SCENARIOS: list[tuple[type[EventPayload], dict[str, Any]]] = [
  (CompanyQuestionFiled, {"status": "open", "createdAt": FILED_AT}),
  (CompanyQuestionAnswered, {"status": "answered", "answeredVia": "whatsapp", "answeredAt": ENDED_AT}),
  (CompanyQuestionClosed, {"status": "closed", "closeReason": "not_relevant", "answeredVia": "app", "answeredAt": ENDED_AT}),
  (CompanyQuestionReopened, {"status": "open", "createdAt": FILED_AT}),
  (CompanyQuestionPrepared, {"operationId": OPERATION_ID}),
]
"""What each door emits (lib/questions: fileQuestion, answerQuestion, closeQuestion, reopenQuestion,
linkQuestionOperation) in the TS scenarios, beside the question id."""

ALLOWED_KEYS = {"questionId", "companyId", "status", "answeredVia", "closeReason", "createdAt", "answeredAt", "operationId"}
"""The keys a public question payload may carry, whatever the event."""


def expect_ids_and_state_only(payload: dict[str, Any], forbidden: list[str]) -> None:
  assert [key for key in payload if key not in ALLOWED_KEYS] == []
  for key in ("question", "why", "options", "evidence", "answer_text", "answerText", "answer_option", "userId", "user_id"):
    assert key not in payload, key
  serialised = json.dumps(payload)
  for value in forbidden:
    assert value not in serialised


def question_event(model: type[EventPayload], state: dict[str, Any], tenant: Tenant) -> EventPayload:
  return model.model_validate({"questionId": QUESTION_ID, **state, "userId": str(tenant.user_id), "companyId": str(tenant.company_id)})


class TestQuestionListEventsAsPublicEvents:
  def test_are_in_the_public_catalogue(self) -> None:
    for event_type in QUESTION_TYPES:
      assert event_type in PUBLIC_WEBHOOK_EVENTS
    assert safe_parse(WebhookEventTypeListSchema, [*QUESTION_TYPES]).success is True

  def test_belong_to_the_event_family_that_needs_agent_read(self) -> None:
    for event_type in QUESTION_TYPES:
      assert [family.scope for family in SCOPED_EVENT_FAMILIES if is_event_of_family(family, event_type)] == ["agent:read"], event_type

  @pytest.mark.parametrize(("model", "state"), QUESTION_SCENARIOS, ids=[m.event_type for m, _ in QUESTION_SCENARIOS])
  @pytest.mark.asyncio
  async def test_reaches_the_subscribed_webhook_with_the_question_by_id_and_its_state_only(
    self, session: AsyncSession, tenant: Tenant, kicks: list[None], monkeypatch: pytest.MonkeyPatch, model: type[EventPayload], state: dict[str, Any]
  ) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id, event_type=model.event_type)
    bus = webhook_bus(monkeypatch, event_log=True)

    await bus.emit(event(question_event(model, state, tenant)), session=session)

    [delivery] = await deliveries(session, tenant.company_id)
    assert (delivery.webhook_id, delivery.company_id, delivery.event_type) == (webhook_id, tenant.company_id, model.event_type)
    assert delivery.payload == {"questionId": QUESTION_ID, **state, "companyId": str(tenant.company_id)}
    expect_ids_and_state_only(delivery.payload, [str(tenant.user_id)])
    assert len(kicks) == 1

  @pytest.mark.parametrize(("model", "state"), QUESTION_SCENARIOS, ids=[m.event_type for m, _ in QUESTION_SCENARIOS])
  @pytest.mark.asyncio
  async def test_is_written_to_the_event_log_the_question_as_its_entity_with_its_state_only(
    self, session: AsyncSession, tenant: Tenant, kicks: list[None], monkeypatch: pytest.MonkeyPatch, model: type[EventPayload], state: dict[str, Any]
  ) -> None:
    bus = webhook_bus(monkeypatch, event_log=True)

    await bus.emit(event(question_event(model, state, tenant)), session=session)

    rows = (
      await session.execute(text("SELECT user_id, company_id, event_type, entity_id, data FROM event_log WHERE company_id = :c"), {"c": tenant.company_id})
    ).all()
    assert [tuple(r) for r in rows] == [
      (tenant.user_id, tenant.company_id, model.event_type, UUID(QUESTION_ID), {"questionId": QUESTION_ID, **state}),
    ]
    expect_ids_and_state_only(rows[0].data, [str(tenant.user_id)])


def test_question_events_carry_a_null_user_when_nobody_is_behind_the_write() -> None:
  company_id = str(uuid4())
  payload = CompanyQuestionFiled(question_id=QUESTION_ID, status="open", created_at=FILED_AT, user_id=None, company_id=company_id)
  assert payload.to_wire() == {"questionId": QUESTION_ID, "status": "open", "createdAt": FILED_AT, "userId": None, "companyId": company_id}
