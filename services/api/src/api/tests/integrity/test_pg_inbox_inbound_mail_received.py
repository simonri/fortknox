"""Port of tests/pg/inbox-inbound-mail-received.pg.test.ts (migration 20260904001000, #2181): the InboundMailReceived catalog
row, the trigger that strips the addresses from its payload, and the per-attachment idempotency index on invoice_inbox_items
being company-scoped, so one mail addressed to two inboxes files once per inbox. test_pg_processing_event_types.py proves
every emitted type is registered.
"""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def record(session: AsyncSession, company_id: UUID, event_type: str, payload: dict[str, Any], aggregate_id: UUID) -> dict[str, Any]:
  async with session.begin_nested():
    inserted = await session.execute(
      text("""
        INSERT INTO processing_history (company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
        VALUES (:c, :a, 'System', :a, :t, CAST(:p AS jsonb), '{"type": "system", "id": "inbound-mail-received-test"}', now())
        RETURNING payload
      """),
      {"c": company_id, "a": aggregate_id, "t": event_type, "p": json.dumps(payload)},
    )
    return inserted.scalar_one()


async def insert_item(session: AsyncSession, seeded: Seeded, email_id: str, attachment_id: str) -> None:
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO invoice_inbox_items (company_id, user_id, status, source, resend_email_id, resend_attachment_id)
        VALUES (:c, :u, 'received', 'email', :e, :a)
      """),
      {"c": seeded.company_id, "u": seeded.user_id, "e": email_id, "a": attachment_id},
    )


class TestInboundMailReceivedEventType:
  async def test_is_registered_in_the_catalog(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT count(*) FROM processing_event_types WHERE event_type = 'InboundMailReceived'") == 1

  async def test_still_refuses_an_unregistered_event_type_through_the_fk(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    with pytest.raises(IntegrityError) as refused:
      await record(session, seeded.company_id, "InboundMailReceivedTypo", {}, uuid4())
    assert getattr(refused.value.orig, "sqlstate", None) == "23503"


class TestInboundMailReceivedPiiStrip:
  async def test_drops_address_and_free_text_keys_on_insert_but_keeps_the_ids_and_codes(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    inbox_id = uuid4()
    kept = {"inbox_id": str(inbox_id), "tags": ["lev"], "unknown_tag_count": 0, "outcome": "attachments"}
    addresses = {
      "recipients": ["anna-andersson-x7f2+lev@example.test"],
      "to": ["anna-andersson-x7f2+lev@example.test"],
      "from": "avsandare@example.test",
      "subject": "Faktura",
    }
    assert await record(session, seeded.company_id, "InboundMailReceived", {**addresses, **kept}, inbox_id) == kept


class TestInvoiceInboxItemsIdempotencyPerCompany:
  async def test_lets_two_companies_file_the_same_mail_attachment_and_refuses_a_repeat_for_one_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    email_id, attachment_id = str(uuid4()), str(uuid4())
    await insert_item(session, a, email_id, attachment_id)
    await insert_item(session, b, email_id, attachment_id)

    # A Resend retry for the same company still dedupes at the index.
    with pytest.raises(IntegrityError) as refused:
      await insert_item(session, a, email_id, attachment_id)
    assert getattr(refused.value.orig, "sqlstate", None) == "23505"

    filed = "SELECT count(*) FROM invoice_inbox_items WHERE resend_email_id = :e AND resend_attachment_id = :a"
    assert await scalar(session, filed, e=email_id, a=attachment_id) == 2

  async def test_keeps_the_old_single_company_index_gone(self, session: AsyncSession) -> None:
    names = await session.scalars(
      text("""
        SELECT indexname FROM pg_indexes WHERE tablename = 'invoice_inbox_items'
           AND indexname IN ('idx_invoice_inbox_items_resend_email_attachment', 'idx_invoice_inbox_items_company_resend_email_attachment')
      """)
    )
    assert list(names) == ["idx_invoice_inbox_items_company_resend_email_attachment"]
