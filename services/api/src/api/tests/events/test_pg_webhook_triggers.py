"""Ports of src/lib/webhooks/__tests__/webhook-triggers.pg.test.ts and webhook-verification.pg.test.ts: the webhook
substrate's integrity triggers and verification columns, kept in SQL (db_objects sql_integrity).

Dropped from webhook-verification.pg.test.ts (PLAN 4.1 step 4: Fortknox has no client database roles, the precedent
of DECISIONS 2026-11-15 platform.tests.01 for credential columns): "refuses a company writer any direct write",
"refuses a company writer who marks an endpoint verified without the handshake" and "refuses a company writer who
inserts an endpoint as already verified or in grace". The guard's role branch is inert here; no API route accepts the
verification columns from a client.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.events.conftest import Tenant, delivery_row, insert_delivery, insert_webhook
from api.tests.fixtures.pg import insert_company, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def update_status(session: AsyncSession, delivery_id: UUID, sets: str) -> int:
  return (await session.execute(text(f"UPDATE webhook_deliveries SET {sets} WHERE id = :id"), {"id": delivery_id})).rowcount  # type: ignore[attr-defined]


async def seeded(session: AsyncSession, tenant: Tenant, status: str) -> UUID:
  webhook_id = await insert_webhook(session, tenant.company_id)
  return await insert_delivery(session, tenant.company_id, webhook_id, status=status)


class TestImmutabilityAndDeleteBlock:
  @pytest.mark.asyncio
  async def test_allows_pending_to_in_flight(self, session: AsyncSession, tenant: Tenant) -> None:
    assert await update_status(session, await seeded(session, tenant, "pending"), "status = 'in_flight'") == 1

  @pytest.mark.asyncio
  async def test_allows_in_flight_to_failed(self, session: AsyncSession, tenant: Tenant) -> None:
    assert await update_status(session, await seeded(session, tenant, "in_flight"), "status = 'failed', attempts = 1") == 1

  @pytest.mark.asyncio
  async def test_allows_failed_to_in_flight(self, session: AsyncSession, tenant: Tenant) -> None:
    assert await update_status(session, await seeded(session, tenant, "failed"), "status = 'in_flight'") == 1

  @pytest.mark.asyncio
  async def test_allows_in_flight_to_delivered(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await seeded(session, tenant, "in_flight")
    assert await update_status(session, delivery_id, "status = 'delivered', delivered_at = now(), response_status = 200") == 1

  @pytest.mark.asyncio
  async def test_rejects_update_on_a_delivered_row(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await seeded(session, tenant, "delivered")
    async with refused(session, r"terminal status \(delivered\) is immutable"):
      await update_status(session, delivery_id, "status = 'pending'")

  @pytest.mark.asyncio
  async def test_rejects_update_on_a_dead_row(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await seeded(session, tenant, "dead")
    async with refused(session, r"terminal status \(dead\) is immutable"):
      await update_status(session, delivery_id, "response_status = 200, response_body = 'rewritten'")

  @pytest.mark.asyncio
  async def test_rejects_delete_on_a_delivered_row(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await seeded(session, tenant, "delivered")
    async with refused(session, r"terminal status \(delivered\) cannot be deleted"):
      await session.execute(text("DELETE FROM webhook_deliveries WHERE id = :id"), {"id": delivery_id})

  @pytest.mark.asyncio
  async def test_rejects_delete_on_a_dead_row(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await seeded(session, tenant, "dead")
    async with refused(session, r"terminal status \(dead\) cannot be deleted"):
      await session.execute(text("DELETE FROM webhook_deliveries WHERE id = :id"), {"id": delivery_id})

  @pytest.mark.asyncio
  async def test_allows_delete_on_a_pending_row(self, session: AsyncSession, tenant: Tenant) -> None:
    delivery_id = await seeded(session, tenant, "pending")
    result = await session.execute(text("DELETE FROM webhook_deliveries WHERE id = :id"), {"id": delivery_id})
    assert result.rowcount == 1  # type: ignore[attr-defined]


class TestCrossTenantInsertGuard:
  @pytest.mark.asyncio
  async def test_rejects_insert_when_the_delivery_company_differs_from_the_webhooks(self, session: AsyncSession, tenant: Tenant) -> None:
    other = await insert_company(session, tenant.user_id)
    webhook_id = await insert_webhook(session, tenant.company_id)
    async with refused(session, r"company_id .+ does not match parent webhooks\.company_id"):
      await insert_delivery(session, other, webhook_id)

  @pytest.mark.asyncio
  async def test_accepts_insert_when_the_companies_match(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id)
    assert (await delivery_row(session, await insert_delivery(session, tenant.company_id, webhook_id))).webhook_id == webhook_id

  @pytest.mark.asyncio
  async def test_allows_insert_with_webhook_id_null(self, session: AsyncSession, tenant: Tenant) -> None:
    assert (await delivery_row(session, await insert_delivery(session, tenant.company_id, None))).webhook_id is None

  @pytest.mark.asyncio
  async def test_rejects_insert_pointing_at_a_non_existent_webhook(self, session: AsyncSession, tenant: Tenant) -> None:
    async with refused(session, r"webhook_deliveries_webhook_id_fkey|foreign key|does not"):
      await insert_delivery(session, tenant.company_id, uuid4())


# ── verification columns and webhooks_verification_guard ─────────────────────────────────────────────────────────


async def read_verification(session: AsyncSession, webhook_id: UUID) -> Any:
  return (
    await session.execute(
      text(
        "SELECT webhook_url, verified_at, verification_grace_ends_at, verification_attempts, verification_last_attempt_at, "  # noqa: ISC002
        "verification_last_error, verification_next_attempt_at, extract(epoch FROM (now() - verification_next_attempt_at))::float AS next_attempt_age_seconds "  # noqa: ISC002
        "FROM webhooks WHERE id = :id"
      ),
      {"id": webhook_id},
    )
  ).one()


async def new_webhook(session: AsyncSession, company_id: UUID) -> UUID:
  webhook_id = uuid4()
  await session.execute(
    text(
      "INSERT INTO webhooks (id, company_id, name, event_type, webhook_url, secret) VALUES (:id, :c, 'pg-test', 'invoice.paid', 'https://example.com/hook', 's')"  # noqa: E501
    ),
    {"id": webhook_id, "c": company_id},
  )
  return webhook_id


async def mark_verified(session: AsyncSession, webhook_id: UUID) -> None:
  await session.execute(
    text(
      "UPDATE webhooks SET verified_at = now() - interval '1 day', verification_grace_ends_at = now() + interval '20 days', "  # noqa: ISC002
      "verification_attempts = 3, verification_last_attempt_at = now() - interval '1 day', verification_last_error = NULL, "  # noqa: ISC002
      "verification_next_attempt_at = NULL WHERE id = :id"
    ),
    {"id": webhook_id},
  )


class TestVerificationColumns:
  @pytest.mark.asyncio
  async def test_starts_unverified_without_grace_due_for_an_automatic_attempt_now(self, session: AsyncSession, tenant: Tenant) -> None:
    row = await read_verification(session, await new_webhook(session, tenant.company_id))
    assert (row.verified_at, row.verification_grace_ends_at, row.verification_attempts, row.verification_last_error) == (None, None, 0, None)
    assert row.verification_next_attempt_at is not None and 0 <= row.next_attempt_age_seconds < 60

  @pytest.mark.asyncio
  async def test_refuses_a_negative_attempt_count_and_an_oversized_error(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await new_webhook(session, tenant.company_id)
    async with refused(session) as r:
      await session.execute(text("UPDATE webhooks SET verification_attempts = -1 WHERE id = :id"), {"id": webhook_id})
    assert r.sqlstate == "23514"
    async with refused(session) as r:
      await session.execute(text("UPDATE webhooks SET verification_last_error = repeat('x', 501) WHERE id = :id"), {"id": webhook_id})
    assert r.sqlstate == "23514"


class TestVerificationGuard:
  @pytest.mark.asyncio
  async def test_resets_verification_and_ends_the_grace_window_on_a_url_change(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await new_webhook(session, tenant.company_id)
    await mark_verified(session, webhook_id)
    await session.execute(text("UPDATE webhooks SET webhook_url = 'https://moved.example.com/hook' WHERE id = :id"), {"id": webhook_id})
    row = await read_verification(session, webhook_id)
    assert row.webhook_url == "https://moved.example.com/hook"
    assert (row.verified_at, row.verification_grace_ends_at, row.verification_attempts, row.verification_last_attempt_at, row.verification_last_error) == (
      None,
      None,
      0,
      None,
      None,
    )
    assert row.next_attempt_age_seconds < 60

  @pytest.mark.asyncio
  async def test_resets_even_when_the_same_statement_tries_to_keep_the_endpoint_verified(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await new_webhook(session, tenant.company_id)
    await mark_verified(session, webhook_id)
    await session.execute(text("UPDATE webhooks SET webhook_url = 'https://moved.example.com/hook', verified_at = now() WHERE id = :id"), {"id": webhook_id})
    assert (await read_verification(session, webhook_id)).verified_at is None

  @pytest.mark.asyncio
  async def test_keeps_verification_through_updates_that_leave_the_url_alone(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await new_webhook(session, tenant.company_id)
    await mark_verified(session, webhook_id)
    await session.execute(text("UPDATE webhooks SET name = 'renamed', active = false WHERE id = :id"), {"id": webhook_id})
    # Rewriting the identical URL is not a change either.
    await session.execute(text("UPDATE webhooks SET webhook_url = 'https://example.com/hook' WHERE id = :id"), {"id": webhook_id})
    row = await read_verification(session, webhook_id)
    assert row.verified_at is not None and row.verification_grace_ends_at is not None and row.verification_attempts == 3

  @pytest.mark.asyncio
  async def test_lets_the_server_record_a_verification(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await new_webhook(session, tenant.company_id)
    await session.execute(
      text(
        "UPDATE webhooks SET verified_at = now(), verification_attempts = 1, verification_last_attempt_at = now(), verification_next_attempt_at = NULL WHERE id = :id"  # noqa: E501
      ),
      {"id": webhook_id},
    )
    row = await read_verification(session, webhook_id)
    assert row.verified_at is not None and row.verification_attempts == 1

  @pytest.mark.asyncio
  async def test_resets_verification_when_a_company_writer_changes_the_url(self, session: AsyncSession, tenant: Tenant) -> None:
    from api.common.db import DBContext, set_session_context

    webhook_id = await new_webhook(session, tenant.company_id)
    await mark_verified(session, webhook_id)
    # The PATCH route's write, as the member: the guard resets the endpoint whoever changes the URL.
    await set_session_context(session, DBContext(user_id=tenant.user_id, company_id=tenant.company_id, actor_type="user"))
    await session.execute(text("UPDATE webhooks SET webhook_url = 'https://moved.example.com/hook' WHERE id = :id"), {"id": webhook_id})
    row = await read_verification(session, webhook_id)
    assert (row.verified_at, row.verification_grace_ends_at) == (None, None)
