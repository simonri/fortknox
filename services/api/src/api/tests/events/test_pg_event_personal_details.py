"""Port of tests/pg/event-personal-details.pg.test.ts (20261124000000_event_personal_details_after_30_days): events are
kept; what can name a person leaves them after 30 days. event_data_without_personal_details (kept SQL) is what stays of
an event; remove_event_personal_details (api.events.retention) applies it to event_log business events and event_outbox
rows older than 30 days; an outbox row keeps its payload while a delivery is owed; and event_log stays append-only apart
from that one change, which the database writes itself.

Dropped (PLAN 4.1 step 4, DECISIONS 2026-11-15 platform.tests.01): "privileges: only the service role runs the removal
and the projection" asserted anon/authenticated/service_role EXECUTE grants; Fortknox has no client database roles and
the removal is a Python service.
"""

import json
from typing import Any
from uuid import UUID

import pytest
from api.events import repository, retention
from api.tests.events.conftest import Tenant
from api.tests.events.test_retention import force_rescanning_plan
from api.tests.fixtures.pg import refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ID = "5f0c8a1e-2b3c-4d5e-8f90-a1b2c3d4e5f6"
CUSTOMER_ID = "0b6f3c2d-1e4a-4b5c-9d8e-7f6a5b4c3d2e"
USER_ID = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"

# An invoice.created payload as emitted: the invoice with its customer and lines.
INVOICE_EVENT: dict[str, Any] = {
  "userId": USER_ID,
  "invoice": {
    "id": ID,
    "invoice_number": "2026-001",
    "invoice_date": "2026-10-01",
    "due_date": "2026-10-31",
    "created_at": "2026-10-01T09:15:00.123+00:00",
    "status": "sent",
    "currency": "SEK",
    "total": 1250.5,
    "is_credit_note": False,
    "our_reference": "Anna Andersson",
    "notes": "Tack för beställningen",
    "customer_id": CUSTOMER_ID,
    "customer": {
      "id": CUSTOMER_ID,
      "name": "Anna Andersson",
      "email": "anna@example.se",
      "phone": "0701234567",
      "address_line1": "Storgatan 1",
      "postal_code": "12345",
      "city": "Stockholm",
      "country": "SE",
      "org_number": "5566778899",
      "personal_number": "198001011234",
      "birth_date": "1980-01-01",
      "customer_type": "individual",
      "default_payment_terms": 30,
      "invoice_email_cc_addresses": ["ekonomi@example.se", "Bo Berg <bo@example.se>"],
    },
    "items": [
      {"description": "Konsulttimmar", "quantity": 2, "unit": "tim", "unit_price": 500, "account_number": "3001", "vat_treatment": "standard_25"},
      {"description": "Resa", "quantity": 1, "unit": "st", "unit_price": 250.5, "account_number": "Bank 1930", "vat_treatment": "Standard 25"},
    ],
    "previous_attributes": {"status": "draft", "our_reference": "Bo"},
    "counterparty_account": "1234",
    "anna@example.se": "a key that is an e-mail address",
    "Anna Andersson": True,
  },
}

# What stays of it: ids, dates, amounts, flags, codes under code keys, BAS accounts under account keys.
INVOICE_EVENT_KEPT: dict[str, Any] = {
  "userId": USER_ID,
  "invoice": {
    "id": ID,
    "invoice_number": None,
    "invoice_date": "2026-10-01",
    "due_date": "2026-10-31",
    "created_at": "2026-10-01T09:15:00.123+00:00",
    "status": "sent",
    "currency": "SEK",
    "total": 1250.5,
    "is_credit_note": False,
    "our_reference": None,
    "notes": None,
    "customer_id": CUSTOMER_ID,
    "customer": {
      "id": CUSTOMER_ID,
      "name": None,
      "email": None,
      "phone": None,
      "address_line1": None,
      "postal_code": None,
      "city": None,
      "country": "SE",
      "org_number": None,
      "personal_number": None,
      "birth_date": None,
      "customer_type": "individual",
      "default_payment_terms": 30,
      "invoice_email_cc_addresses": [None, None],
    },
    "items": [
      {"description": None, "quantity": 2, "unit": "tim", "unit_price": 500, "account_number": "3001", "vat_treatment": "standard_25"},
      {"description": None, "quantity": 1, "unit": "st", "unit_price": 250.5, "account_number": None, "vat_treatment": None},
    ],
    "previous_attributes": {"status": "draft", "our_reference": None},
    "counterparty_account": None,
  },
}


async def remove_batch(session: AsyncSession, limit: int = 1000) -> int:
  return await retention.remove_event_personal_details(session, p_limit=limit)


async def drain(session: AsyncSession) -> None:
  """Run batches until none is left: rows other tests committed are done first."""
  for _ in range(100):
    if await remove_batch(session, 10000) == 0:
      return
  raise AssertionError("remove_event_personal_details did not finish")


async def insert_event(session: AsyncSession, tenant: Tenant, event_type: str, data: Any, days: int) -> int:
  return (
    await session.execute(
      text(
        "INSERT INTO event_log (user_id, company_id, event_type, data, created_at) "  # noqa: ISC002
        "VALUES (:u, :c, :t, CAST(:d AS jsonb), now() - make_interval(days => :days)) RETURNING sequence"
      ),
      {"u": tenant.user_id, "c": tenant.company_id, "t": event_type, "d": json.dumps(data), "days": days},
    )
  ).scalar_one()


async def event_row(session: AsyncSession, sequence: int) -> dict[str, Any]:
  row = (
    await session.execute(text("SELECT data, personal_details_removed_at IS NOT NULL AS removed FROM event_log WHERE sequence = :s"), {"s": sequence})
  ).one()
  return {"data": row.data, "removed": row.removed}


async def enqueue(session: AsyncSession, company_id: UUID, payload: Any, consumers: list[str]) -> int:
  outbox_id = await repository.enqueue_event(session, event_type="invoice.created", company_id=company_id, payload=payload, consumer_ids=consumers)
  assert outbox_id is not None
  return outbox_id


async def age_outbox(session: AsyncSession, outbox_id: int, days: int) -> None:
  await session.execute(text("UPDATE event_outbox SET created_at = now() - make_interval(days => :d) WHERE id = :id"), {"id": outbox_id, "d": days})


async def settle(session: AsyncSession, outbox_id: int, status: str, days: int) -> None:
  await session.execute(
    text("UPDATE event_deliveries SET status = :s, done_at = CASE WHEN :s = 'done' THEN now() ELSE NULL END, lease_until = NULL WHERE outbox_id = :id"),
    {"id": outbox_id, "s": status},
  )
  await age_outbox(session, outbox_id, days)


async def outbox_row(session: AsyncSession, outbox_id: int) -> dict[str, Any]:
  row = (
    await session.execute(text("SELECT payload, personal_details_removed_at IS NOT NULL AS removed FROM event_outbox WHERE id = :id"), {"id": outbox_id})
  ).one()
  return {"payload": row.payload, "removed": row.removed}


class TestEventDataWithoutPersonalDetails:
  @pytest.mark.asyncio
  async def test_keeps_ids_dates_amounts_flags_and_codes_and_removes_names_contact_details_and_free_text(self, session: AsyncSession) -> None:
    kept = (await session.execute(text("SELECT public.event_data_without_personal_details(CAST(:d AS jsonb))"), {"d": json.dumps(INVOICE_EVENT)})).scalar_one()
    assert kept == INVOICE_EVENT_KEPT

  @pytest.mark.asyncio
  async def test_leaves_data_that_names_nobody_as_it_was(self, session: AsyncSession) -> None:
    plain = {
      "entry": {"id": ID, "entry_date": "2026-10-01", "voucher_number": 7, "lines": [{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}]}
    }
    row = (
      await session.execute(
        text(
          "SELECT public.event_data_without_personal_details(CAST(:d AS jsonb)) AS kept, "  # noqa: ISC002
          "public.event_data_without_personal_details(public.event_data_without_personal_details(CAST(:d AS jsonb))) AS again"
        ),
        {"d": json.dumps(plain)},
      )
    ).one()
    assert row.kept == plain
    assert row.again == plain


class TestRemoveEventPersonalDetailsOnEventLog:
  @pytest.mark.asyncio
  async def test_takes_personal_details_out_of_business_events_past_30_days_newer_events_and_agent_telemetry_keep_theirs(
    self, session: AsyncSession, tenant: Tenant
  ) -> None:
    await drain(session)
    old = await insert_event(session, tenant, "invoice.created", INVOICE_EVENT, 31)
    ancient = await insert_event(session, tenant, "transaction.synced", INVOICE_EVENT, 400)
    recent = await insert_event(session, tenant, "invoice.created", INVOICE_EVENT, 29)
    telemetry = await insert_event(session, tenant, "mcp.tool_called", INVOICE_EVENT, 31)

    assert await remove_batch(session) == 2
    assert await event_row(session, old) == {"data": INVOICE_EVENT_KEPT, "removed": True}
    assert await event_row(session, ancient) == {"data": INVOICE_EVENT_KEPT, "removed": True}
    assert await event_row(session, recent) == {"data": INVOICE_EVENT, "removed": False}
    assert await event_row(session, telemetry) == {"data": INVOICE_EVENT, "removed": False}

    # Done is done: the next night finds nothing.
    assert await remove_batch(session) == 0

  @pytest.mark.asyncio
  async def test_does_at_most_p_limit_rows_of_each_table_per_call_oldest_first(self, session: AsyncSession, tenant: Tenant) -> None:
    await drain(session)
    oldest = await insert_event(session, tenant, "customer.created", INVOICE_EVENT, 90)
    middle = await insert_event(session, tenant, "customer.created", INVOICE_EVENT, 60)
    newest = await insert_event(session, tenant, "customer.created", INVOICE_EVENT, 45)
    await force_rescanning_plan(session)

    assert await remove_batch(session, 2) == 2
    assert (await event_row(session, oldest))["removed"] is True
    assert (await event_row(session, middle))["removed"] is True
    assert (await event_row(session, newest))["removed"] is False
    assert await remove_batch(session, 2) == 1
    assert (await event_row(session, newest))["removed"] is True

  @pytest.mark.asyncio
  async def test_refuses_a_batch_size_out_of_range(self, session: AsyncSession) -> None:
    for limit in (0, 10001):
      with pytest.raises(retention.InvalidParameterValue) as raised:
        await remove_batch(session, limit)
      assert raised.value.sqlstate == "22023"


class TestEventLogStaysAppendOnly:
  @pytest.mark.asyncio
  async def test_allows_one_update_setting_personal_details_removed_at_and_writes_data_itself(self, session: AsyncSession, tenant: Tenant) -> None:
    sequence = await insert_event(session, tenant, "invoice.created", INVOICE_EVENT, 1)

    for sets in (
      """data = '{"forged": true}'""",
      # The marker cannot carry another change with it.
      """personal_details_removed_at = now(), data = '{"forged": true}'""",
      "personal_details_removed_at = now(), event_type = 'invoice.paid'",
    ):
      async with refused(session) as refusal:
        await session.execute(text(f"UPDATE event_log SET {sets} WHERE sequence = :s"), {"s": sequence})
      assert refusal.sqlstate == "23514", sets
    assert await event_row(session, sequence) == {"data": INVOICE_EVENT, "removed": False}

    await session.execute(text("UPDATE event_log SET personal_details_removed_at = now() WHERE sequence = :s"), {"s": sequence})
    assert await event_row(session, sequence) == {"data": INVOICE_EVENT_KEPT, "removed": True}

    # Once set, nothing changes it, the marker included.
    for sets in ("personal_details_removed_at = now()", "personal_details_removed_at = NULL"):
      async with refused(session) as refusal:
        await session.execute(text(f"UPDATE event_log SET {sets} WHERE sequence = :s"), {"s": sequence})
      assert refusal.sqlstate == "23514", sets

    # Deleting is unchanged: a company's events go with it.
    deleted = await session.execute(text("DELETE FROM event_log WHERE sequence = :s"), {"s": sequence})
    assert deleted.rowcount == 1  # type: ignore[attr-defined]


class TestRemoveEventPersonalDetailsOnEventOutbox:
  @pytest.mark.asyncio
  async def test_takes_personal_details_out_of_events_past_30_days_once_no_delivery_is_owed(self, session: AsyncSession, tenant: Tenant) -> None:
    await drain(session)
    company_id = tenant.company_id
    done = await enqueue(session, company_id, INVOICE_EVENT, ["webhooks"])
    await settle(session, done, "done", 31)
    dead = await enqueue(session, company_id, INVOICE_EVENT, ["webhooks"])
    await settle(session, dead, "dead", 31)
    owed = await enqueue(session, company_id, INVOICE_EVENT, ["webhooks"])
    await age_outbox(session, owed, 40)
    recent = await enqueue(session, company_id, INVOICE_EVENT, ["webhooks"])
    await settle(session, recent, "done", 29)

    assert await remove_batch(session) == 2
    assert await outbox_row(session, done) == {"payload": INVOICE_EVENT_KEPT, "removed": True}
    assert await outbox_row(session, dead) == {"payload": INVOICE_EVENT_KEPT, "removed": True}
    # The consumer still runs on the payload.
    assert await outbox_row(session, owed) == {"payload": INVOICE_EVENT, "removed": False}
    assert await outbox_row(session, recent) == {"payload": INVOICE_EVENT, "removed": False}

    # Once its delivery is done, the next night takes it.
    await settle(session, owed, "done", 40)
    assert await remove_batch(session) == 1
    assert await outbox_row(session, owed) == {"payload": INVOICE_EVENT_KEPT, "removed": True}
