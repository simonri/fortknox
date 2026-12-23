"""Port of tests/pg/event-log-first-use-period-lock.pg.test.ts: the lock route writes the period.locked row to event_log
before it returns (the 2026-09-30 audit found it missing for 636 of 758 locks: the route never wired the bus).

Accounted loaded lib/init on the first emit and counted its loads; Fortknox wires the event handlers at import time
(api.events.registry; DECISIONS 2026-12-02, events.delta.01), so that half has no counterpart, as in
tests/integrity/test_pg_event_log_first_use_invoice_sent.py. The route runs whole, through the app.
"""

from uuid import UUID

import httpx
import pytest
from api.events import registry
from api.models.user import User
from api.tests.banking.pg_world import rows
from api.tests.bookkeeping.conftest import insert_period, period_row
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_the_lock_route_writes_the_event_log_row_before_it_returns(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  registry.register_all()
  period_id = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31", name="2026")

  response = await client.post(f"/bookkeeping/fiscal-periods/{period_id}/lock")

  assert response.status_code == 200
  assert await rows(session, "SELECT event_type, entity_id, user_id FROM event_log WHERE company_id = :c ORDER BY sequence", c=company) == [
    {"event_type": "period.locked", "entity_id": period_id, "user_id": user.id}
  ]
  assert (await period_row(session, period_id))["locked_at"] is not None
