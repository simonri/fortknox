"""Port of tests/pg/webhook-event-types.pg.test.ts (migration 20261016001000_webhooks_event_types): a subscription lists
one or more event types in webhooks.event_types; webhooks.event_type stays and always names a listed type. The
webhooks_sync_event_types trigger keeps the two consistent for writers that know only one of them, and the CHECKs refuse
a contradiction instead of guessing.

Dropped (PLAN 4.1 step 4, DECISIONS 2026-11-15 platform.tests.01): "end users can read the new column, like every other
non-credential column" asserted the `authenticated` role's column privilege; Fortknox has no client database roles.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.events.conftest import Tenant
from api.tests.fixtures.pg import refused
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text


async def insert_webhook(session: AsyncSession, company_id: UUID, **fields: Any) -> UUID:
  """Insert with exactly the given columns besides the required ones, as a writer that knows only some of them."""
  webhook_id = uuid4()
  columns = ["id", "company_id", "name", "webhook_url", "secret", *fields]
  statement = text(f"INSERT INTO webhooks ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)})")
  if "event_types" in fields:
    statement = statement.bindparams(bindparam("event_types", type_=ARRAY(Text)))
  await session.execute(
    statement,
    {"id": webhook_id, "company_id": company_id, "name": "pg-test", "webhook_url": "https://example.com/hook", "secret": f"whsec_{uuid4().hex}", **fields},
  )
  return webhook_id


async def read_types(session: AsyncSession, webhook_id: UUID) -> dict[str, Any]:
  row = (await session.execute(text("SELECT event_type, event_types FROM webhooks WHERE id = :id"), {"id": webhook_id})).one()
  return {"event_type": row.event_type, "event_types": row.event_types}


class TestWritersThatKnowOneColumn:
  @pytest.mark.asyncio
  async def test_a_legacy_insert_with_only_event_type_gets_a_one_entry_list(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id, event_type="invoice.paid")
    assert await read_types(session, webhook_id) == {"event_type": "invoice.paid", "event_types": ["invoice.paid"]}

  @pytest.mark.asyncio
  async def test_an_insert_with_only_event_types_gets_event_type_the_first_entry(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id, event_types=["journal_entry.committed", "invoice.paid"])
    assert await read_types(session, webhook_id) == {
      "event_type": "journal_entry.committed",
      "event_types": ["journal_entry.committed", "invoice.paid"],
    }

  @pytest.mark.asyncio
  async def test_an_empty_list_is_filled_from_event_type(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id, event_type="period.locked", event_types=[])
    assert await read_types(session, webhook_id) == {"event_type": "period.locked", "event_types": ["period.locked"]}

  @pytest.mark.asyncio
  async def test_a_legacy_update_of_only_event_type_moves_the_list_with_it(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id, event_types=["invoice.paid", "invoice.sent"])
    await session.execute(text("UPDATE webhooks SET event_type = 'customer.created' WHERE id = :id"), {"id": webhook_id})
    assert await read_types(session, webhook_id) == {"event_type": "customer.created", "event_types": ["customer.created"]}

  @pytest.mark.asyncio
  async def test_replacing_the_list_without_the_current_event_type_moves_event_type_to_the_new_first_entry(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id, event_types=["invoice.paid", "invoice.sent"])
    await session.execute(text("UPDATE webhooks SET event_types = ARRAY['period.locked', 'period.unlocked'] WHERE id = :id"), {"id": webhook_id})
    assert await read_types(session, webhook_id) == {"event_type": "period.locked", "event_types": ["period.locked", "period.unlocked"]}

  @pytest.mark.asyncio
  async def test_replacing_the_list_with_one_that_still_holds_event_type_keeps_it(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id, event_types=["invoice.paid"])
    await session.execute(text("UPDATE webhooks SET event_types = ARRAY['credit_note.created', 'invoice.paid'] WHERE id = :id"), {"id": webhook_id})
    assert await read_types(session, webhook_id) == {"event_type": "invoice.paid", "event_types": ["credit_note.created", "invoice.paid"]}

  @pytest.mark.asyncio
  async def test_the_service_role_the_v1_routes_writes_both_columns(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id, event_type="invoice.paid")
    await session.execute(
      text("UPDATE webhooks SET event_type = 'agi.generated', event_types = ARRAY['agi.generated', 'salary_run.booked'] WHERE id = :id"), {"id": webhook_id}
    )
    assert await read_types(session, webhook_id) == {"event_type": "agi.generated", "event_types": ["agi.generated", "salary_run.booked"]}


class TestShapeGuarantees:
  @pytest.mark.asyncio
  async def test_refuses_an_event_type_that_is_not_listed_when_both_are_set(self, session: AsyncSession, tenant: Tenant) -> None:
    async with refused(session) as refusal:
      await insert_webhook(session, tenant.company_id, event_type="invoice.paid", event_types=["period.locked"])
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "webhooks_event_type_listed")

  @pytest.mark.asyncio
  async def test_refuses_a_null_inside_the_list(self, session: AsyncSession, tenant: Tenant) -> None:
    async with refused(session) as refusal:
      await session.execute(
        text(
          "INSERT INTO webhooks (company_id, name, webhook_url, secret, event_types) "  # noqa: ISC002
          "VALUES (:c, 'pg-test', 'https://example.com/hook', 'whsec_x', ARRAY['invoice.paid', NULL])"
        ),
        {"c": tenant.company_id},
      )
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "webhooks_event_types_no_null")

  @pytest.mark.asyncio
  async def test_refuses_a_row_with_neither_column(self, session: AsyncSession, tenant: Tenant) -> None:
    async with refused(session) as refusal:
      await insert_webhook(session, tenant.company_id)
    assert refusal.sqlstate == "23502"


class TestTheDispatchLookup:
  @pytest.mark.asyncio
  async def test_matches_a_webhook_on_any_listed_type_and_not_on_an_unlisted_one(self, session: AsyncSession, tenant: Tenant) -> None:
    multi = await insert_webhook(session, tenant.company_id, event_types=["invoice.paid", "journal_entry.committed"])
    legacy = await insert_webhook(session, tenant.company_id, event_type="journal_entry.committed")

    # The filter api.webhooks.handler.fan_out_to_webhooks runs: event_types @> {<type>}.
    async def match(event_type: str) -> list[UUID]:
      rows = await session.execute(
        text("SELECT id FROM webhooks WHERE company_id = :c AND event_types @> ARRAY[CAST(:t AS text)] AND active AND disabled_at IS NULL ORDER BY id"),
        {"c": tenant.company_id, "t": event_type},
      )
      return sorted(r.id for r in rows)

    assert await match("journal_entry.committed") == sorted([multi, legacy])
    assert await match("invoice.paid") == [multi]
    assert await match("period.locked") == []
