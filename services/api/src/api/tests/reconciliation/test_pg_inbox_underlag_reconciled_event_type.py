"""Port of tests/pg/inbox-underlag-reconciled-event-type.pg.test.ts (migration 20260828154800): the
InboxUnderlagReconciled processing-history event type is in the catalog (0002_reference_data) and a row of it passes
the event_type FK. reconcileStrandedInboxUnderlag swallows an append failure, so an unregistered type would only show in
the logs."""

import json
from uuid import uuid4

import pytest
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestInboxUnderlagReconciledEventType:
  async def test_registers_inbox_underlag_reconciled_in_the_processing_history_catalog(self, session: AsyncSession) -> None:
    rows = (await session.execute(text("SELECT event_type FROM processing_event_types WHERE event_type = 'InboxUnderlagReconciled'"))).mappings().all()
    assert [dict(r) for r in rows] == [{"event_type": "InboxUnderlagReconciled"}]

  async def test_accepts_an_inbox_underlag_reconciled_row_through_the_event_type_fk(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx_id = uuid4()
    rows = (
      (
        await session.execute(
          text("""
            INSERT INTO processing_history (company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
            VALUES (:c, :tx, 'BankTransaction', :tx, 'InboxUnderlagReconciled', CAST(:payload AS jsonb),
                    '{"type":"system","id":"inbox-underlag-reconcile"}', now())
            RETURNING event_type
          """),
          {"c": s.company_id, "tx": tx_id, "payload": json.dumps({"transaction_id": str(tx_id), "inbox_item_ids": [], "source": "inbox-underlag-reconcile"})},
        )
      )
      .mappings()
      .all()
    )
    assert [dict(r) for r in rows] == [{"event_type": "InboxUnderlagReconciled"}]
