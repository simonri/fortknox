"""Port of tests/pg/processing-event-types.pg.test.ts: the anti-drift guard for behandlingshistorik event types.

processing_history.event_type has an FK to processing_event_types, and every append_processing_history call site is
best-effort, so an event type missing from the catalog silently loses its audit record. PROCESSING_EVENT_TYPES in
api.audit.processing_history is the code's half of the contract; this test is the database's half.

Each insert runs in the session fixture's transaction, which is rolled back, as the TS did with BEGIN/ROLLBACK.
"""

import json
from uuid import uuid4

import pytest
from api.audit.processing_history import PROCESSING_EVENT_TYPES
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACTOR = '{"type":"system","id":"processing-event-types-test"}'

INSERT = text("""
  INSERT INTO processing_history
    (company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
  VALUES (:c, :a, 'System', :a, :t, CAST(:payload AS jsonb), CAST(:actor AS jsonb), now())
  RETURNING event_type, payload
""")


class TestProcessingEventTypesCatalog:
  async def test_registers_every_event_type_the_code_can_emit(self, session: AsyncSession) -> None:
    catalog = set((await session.execute(text("SELECT event_type FROM processing_event_types"))).scalars())
    # Superset, never equality: the seed holds aspirational types with no emitter today.
    missing = sorted(t for t in PROCESSING_EVENT_TYPES if t not in catalog)
    assert missing == []

  async def test_accepts_a_row_for_every_registered_type_through_the_event_type_fk(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for event_type in PROCESSING_EVENT_TYPES:
      row = (await session.execute(INSERT, {"c": seeded.company_id, "a": uuid4(), "t": event_type, "payload": "{}", "actor": ACTOR})).one()
      assert row.event_type == event_type

  @pytest.mark.parametrize("event_type", ["RateLimitedDropped", "AttachmentsTruncated"])
  async def test_strips_sender_address_and_subject_from_the_payload_on_insert(self, session: AsyncSession, event_type: str) -> None:
    seeded = await seed_company(session)
    payload = json.dumps({"from": "avsandare@example.com", "subject": "Faktura 12345", "reason": "rate_limited", "count": 3})
    row = (await session.execute(INSERT, {"c": seeded.company_id, "a": uuid4(), "t": event_type, "payload": payload, "actor": ACTOR})).one()
    assert "from" not in row.payload
    assert "subject" not in row.payload
    # Everything that is not PII survives: this is a strip, not a wipe.
    assert row.payload["reason"] == "rate_limited"
    assert row.payload["count"] == 3

  async def test_leaves_payloads_for_other_event_types_untouched(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    payload = json.dumps({"from": "keep-me", "subject": "keep-me-too"})
    row = (await session.execute(INSERT, {"c": seeded.company_id, "a": uuid4(), "t": "DocumentDuplicateSkipped", "payload": payload, "actor": ACTOR})).one()
    assert row.payload["from"] == "keep-me"
    assert row.payload["subject"] == "keep-me-too"
