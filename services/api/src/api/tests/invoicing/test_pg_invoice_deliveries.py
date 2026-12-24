"""Port of src/lib/invoices/__tests__/invoice-deliveries.pg.test.ts (27 cases, invoicing.api.06) on real Postgres.

The immutability, tenant, retention and recipient-shape rules are the baseline's kept triggers and CHECKs, so those
cases run the TS's statements as they are. The service-only RPCs are their Python ports: reserve/capture/finalize in
api.invoices.invoice_deliveries, the summaries in api.invoices.delivery_summaries, the evidence export and the PII
redaction in api.invoices.delivery_evidence, the delivered document lookup in api.documents.service.

Translations (PLAN 4.1 step 4, the precedents of DECISIONS platform.tests.01, auth.tests.01, documents.tests.01):
- withServiceRoleContext is the trusted server path (no signed-in user); withUserContext is `as_user`.
- The RLS read isolation runs inside tenancy's company_scope over the ORM, as tests/integrity/test_pg_tenant_isolation
  does.
- "denies inserts to a viewer" keeps the behavior and loses the role switch: Fortknox's delivery writers
  (record_manual_invoice_delivery, reserve_invoice_delivery) refuse a viewer.
- "restricts fixed invoice email recipient settings": company_settings_update is the predicate the settings writes
  carry (`AND public.user_is_company_admin(company_id)`), as tests/integrity/test_pg_company_settings_admin_gate does.
- Not ported, no client database role: the sender-only direct SELECTs of "keeps exact payload sender-only" (a member's
  and the sender's own read of the row), and in "denies direct delivery writes" the member INSERT, the sender's direct
  UPDATE and the two `permission denied` EXECUTE refusals. Their other assertions stay.
- The 8 cases that call apply_invoice_delivery_provider_event/_status (import_export, unported) run against its stubs
  in api.sie.service and are needs_stub.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.documents.repository import RpcError as DocumentRpcError
from api.documents.service import latest_sent_invoice_delivery_document
from api.invoices import invoice_deliveries
from api.invoices import jobs as invoice_jobs
from api.invoices.delivery_evidence import export_invoice_delivery_evidence, redact_expired_invoice_delivery_pii
from api.invoices.delivery_summaries import list_invoice_delivery_summaries
from api.invoices.issue_and_book import InvoiceDeliverySnapshotError, record_manual_invoice_delivery
from api.models.invoicing import InvoiceDelivery
from api.parties.rpc import RpcError
from api.sie import service as sie_service
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SHA = "a" * 64
PROVIDER_STUB = "api.sie.service.apply_invoice_delivery_provider_event"


async def insert_invoice(session: AsyncSession, user_id: UUID, company_id: UUID) -> UUID:
  customer_id, invoice_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Delivery History Customer')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
         vat_treatment, vat_rate, moms_ruta, status)
      VALUES (:id, :u, :c, :cust, :num, '2026-07-22', '2026-08-21', 'SEK', 1000, 250, 1250, 'standard_25', 25, '10', 'sent')
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "cust": customer_id, "num": f"F-{str(uuid4())[:8]}"},
  )
  return invoice_id


async def insert_document(session: AsyncSession, user_id: UUID, company_id: UUID) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash)
      VALUES (:id, :u, :c, :path, 'invoice.pdf', 1024, 'application/pdf', :sha)
    """),
    {"id": document_id, "u": user_id, "c": company_id, "path": f"documents/{user_id}/{document_id}.pdf", "sha": SHA},
  )
  return document_id


async def insert_manual_delivery(session: AsyncSession, user_id: UUID, company_id: UUID, invoice_id: UUID) -> UUID:
  delivery_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoice_deliveries (id, user_id, company_id, invoice_id, channel, status, sent_at)
      VALUES (:id, :u, :c, :i, 'manual', 'marked_sent', now())
    """),
    {"id": delivery_id, "u": user_id, "c": company_id, "i": invoice_id},
  )
  return delivery_id


async def insert_pending_email_delivery(
  session: AsyncSession,
  user_id: UUID,
  company_id: UUID,
  invoice_id: UUID,
  document_id: UUID,
  *,
  retention_expires_at: date | None = None,
  to_addresses: list[str] | None = None,
  cc_addresses: list[str] | None = None,
  bcc_addresses: list[str] | None = None,
) -> UUID:
  delivery_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoice_deliveries
        (id, user_id, company_id, invoice_id, channel, status, to_addresses, cc_addresses, bcc_addresses, reply_to, from_name,
         subject, body_text, body_html, document_attachment_id, attachment_filename, attachment_content_type,
         attachment_sha256, retention_expires_at)
      VALUES (:id, :u, :c, :i, 'email', 'pending', :to, :cc, :bcc, 'sender@example.com', 'Example AB', 'Faktura F-1001',
              'Exact plain text', '<p>Exact HTML</p>', :d, 'invoice.pdf', 'application/pdf', :sha, :ret)
    """),
    {
      "id": delivery_id,
      "u": user_id,
      "c": company_id,
      "i": invoice_id,
      "d": document_id,
      "sha": SHA,
      "ret": retention_expires_at,
      "to": to_addresses if to_addresses is not None else ["customer@example.com"],
      "cc": cc_addresses if cc_addresses is not None else ["copy@example.com"],
      "bcc": bcc_addresses if bcc_addresses is not None else ["archive@example.com"],
    },
  )
  return delivery_id


async def insert_sent_email_delivery(
  session: AsyncSession, user_id: UUID, company_id: UUID, invoice_id: UUID, document_id: UUID, **kwargs: Any
) -> tuple[UUID, str]:
  """A delivery already handed to the provider: the only state a provider report can attach to."""
  delivery_id = await insert_pending_email_delivery(session, user_id, company_id, invoice_id, document_id, **kwargs)
  provider_message_id = f"provider-{uuid4()}"
  await session.execute(
    text("UPDATE invoice_deliveries SET status = 'sent', provider = 'resend', provider_message_id = :m, sent_at = now() WHERE id = :id"),
    {"id": delivery_id, "m": provider_message_id},
  )
  return delivery_id, provider_message_id


async def mark_sent(session: AsyncSession, delivery_id: UUID) -> None:
  await session.execute(text("UPDATE invoice_deliveries SET status = 'sent', sent_at = now() WHERE id = :id"), {"id": delivery_id})


async def seed_delivery_parts(session: AsyncSession) -> tuple[UUID, UUID, UUID, UUID]:
  c = await seed_company(session)
  invoice_id = await insert_invoice(session, c.user_id, c.company_id)
  document_id = await insert_document(session, c.user_id, c.company_id)
  return c.user_id, c.company_id, invoice_id, document_id


async def add_member(session: AsyncSession, company_id: UUID, role: str) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, company_id, user_id, role)
  return user_id


def ts(value: str) -> datetime:
  return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


# ── invoice_deliveries.pg: immutable delivery evidence ──────────────────────────────────────────────────────────


class TestImmutableDeliveryEvidence:
  async def test_allows_only_a_pending_to_terminal_transition_and_then_locks_the_row(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id = await insert_pending_email_delivery(session, user_id, company_id, invoice_id, document_id)

    await session.execute(
      text("UPDATE invoice_deliveries SET status = 'sent', provider = 'resend', provider_message_id = 'provider-1', sent_at = now() WHERE id = :id"),
      {"id": delivery_id},
    )

    async with refused(session, r"(?i)terminal invoice delivery.*immutable"):
      await session.execute(text("UPDATE invoice_deliveries SET body_text = 'tampered' WHERE id = :id"), {"id": delivery_id})
    await session.execute(text("DELETE FROM invoice_deliveries WHERE id = :id"), {"id": delivery_id})
    retained = (await session.execute(text("SELECT id FROM invoice_deliveries WHERE id = :id"), {"id": delivery_id})).all()
    delete_audit = (
      await session.execute(
        text("""
          SELECT old_state FROM audit_log
          WHERE table_name = 'invoice_deliveries' AND record_id = :id AND action = 'SECURITY_EVENT'
          ORDER BY created_at DESC LIMIT 1
        """),
        {"id": delivery_id},
      )
    ).all()
    assert len(retained) == 1
    assert len(delete_audit) == 1
    assert "body_text" not in delete_audit[0].old_state
    assert "to_addresses" not in delete_audit[0].old_state

  async def test_blocks_payload_changes_while_finalizing_a_pending_email(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id = await insert_pending_email_delivery(session, user_id, company_id, invoice_id, document_id)

    async with refused(session, r"(?i)invoice delivery payload is immutable"):
      await session.execute(
        text("UPDATE invoice_deliveries SET status = 'sent', sent_at = now(), subject = 'Changed subject' WHERE id = :id"), {"id": delivery_id}
      )
    async with refused(session, r"(?i)invoice delivery payload is immutable"):
      await session.execute(
        text("UPDATE invoice_deliveries SET status = 'sent', sent_at = now(), bcc_addresses = ARRAY['changed@example.com'] WHERE id = :id"),
        {"id": delivery_id},
      )

  async def test_rejects_invoice_and_document_references_from_another_company(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    invoice_a = await insert_invoice(session, a.user_id, a.company_id)
    document_b = await insert_document(session, b.user_id, b.company_id)

    async with refused(session, r"(?i)invoice delivery invoice/company mismatch"):
      await insert_manual_delivery(session, b.user_id, b.company_id, invoice_a)
    async with refused(session, r"(?i)invoice delivery document/company mismatch"):
      await insert_pending_email_delivery(session, a.user_id, a.company_id, invoice_a, document_b)

  async def test_prevents_deletion_of_the_exact_pdf_after_a_successful_send(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id = await insert_pending_email_delivery(session, user_id, company_id, invoice_id, document_id)
    await mark_sent(session, delivery_id)

    async with refused(session, r"(?i)exact PDF sent with a customer invoice"):
      await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": document_id})

  async def test_isolates_delivery_history_by_company(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    delivery_a = await insert_manual_delivery(session, a.user_id, a.company_id, await insert_invoice(session, a.user_id, a.company_id))
    await insert_manual_delivery(session, b.user_id, b.company_id, await insert_invoice(session, b.user_id, b.company_id))

    async with company_scope(session, a.user_id, a.company_id):
      visible = (await session.execute(select(InvoiceDelivery.id).where(InvoiceDelivery.company_id.in_([a.company_id, b.company_id])))).scalars().all()

    assert visible == [delivery_a]

  async def test_keeps_exact_payload_for_the_evidence_export_and_exposes_masked_summaries_to_members(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    member_id = await add_member(session, company_id, "member")
    delivery_id = await insert_pending_email_delivery(session, user_id, company_id, invoice_id, document_id)
    await mark_sent(session, delivery_id)

    async with as_user(session, member_id):
      summary = await list_invoice_delivery_summaries(session, company_id, invoice_id)
    assert len(summary) == 1
    assert summary[0]["id"] == str(delivery_id)
    assert summary[0]["to_addresses"] == ["***@example.com"]
    assert summary[0]["cc_addresses"] == ["***@example.com"]
    assert summary[0]["attachment_filename"] == "invoice.pdf"
    assert "bcc_addresses" not in summary[0]
    assert "body_text" not in summary[0]

    assert await latest_sent_invoice_delivery_document(session, member_id, company_id, invoice_id) == document_id

    other = await seed_company(session)
    other_invoice_id = await insert_invoice(session, other.user_id, other.company_id)
    other_document_id = await insert_document(session, other.user_id, other.company_id)
    other_delivery_id = await insert_pending_email_delivery(session, other.user_id, other.company_id, other_invoice_id, other_document_id)
    await mark_sent(session, other_delivery_id)

    assert await latest_sent_invoice_delivery_document(session, member_id, company_id, other_invoice_id) is None
    with pytest.raises(DocumentRpcError, match=r"(?i)not authorized to find delivered invoice document"):
      await latest_sent_invoice_delivery_document(session, member_id, other.company_id, other_invoice_id)

    with pytest.raises(RpcError, match=r"(?i)owner or admin role required") as raised:
      async with as_user(session, member_id):
        await export_invoice_delivery_evidence(session, company_id)
    assert raised.value.code == "42501"

    async with as_user(session, user_id):
      owner_export = await export_invoice_delivery_evidence(session, company_id)
    assert [{"id": r["id"], "bcc_addresses": r["bcc_addresses"]} for r in owner_export if r["id"] == str(delivery_id)] == [
      {"id": str(delivery_id), "bcc_addresses": ["archive@example.com"]}
    ]
    assert next(r for r in owner_export if r["id"] == str(delivery_id))["body_text"] == "Exact plain text"

  async def test_denies_inserts_to_a_viewer(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, _ = await seed_delivery_parts(session)
    viewer_id = await add_member(session, company_id, "viewer")

    with pytest.raises(InvoiceDeliverySnapshotError, match="not a writable company member"):
      await record_manual_invoice_delivery(session, company_id=company_id, user_id=viewer_id, invoice_id=str(invoice_id))
    with pytest.raises(InvoiceDeliverySnapshotError, match="not a writable company member"):
      await invoice_deliveries.reserve_invoice_delivery(session, company_id=company_id, user_id=viewer_id, invoice_id=invoice_id)
    count = (await session.execute(text("SELECT count(*) FROM invoice_deliveries WHERE invoice_id = :i"), {"i": invoice_id})).scalar_one()
    assert count == 0

  @pytest.mark.needs_stub(PROVIDER_STUB)
  async def test_denies_direct_delivery_writes_and_unsupported_provider_events(self, session: AsyncSession) -> None:
    with pytest.raises(RpcError, match=r"(?i)unsupported invoice delivery provider status"):
      await sie_service.apply_invoice_delivery_provider_event(session, "resend", "msg-1", "opened", datetime.now(UTC), None, ["customer@example.com"])

  async def test_uses_server_only_functions_for_reservation_payload_capture_and_finalization(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)

    delivery_id = await invoice_deliveries.reserve_invoice_delivery(session, company_id=company_id, user_id=user_id, invoice_id=invoice_id)
    reused = await invoice_deliveries.reserve_invoice_delivery(session, company_id=company_id, user_id=user_id, invoice_id=invoice_id)
    assert reused == delivery_id

    captured = await invoice_deliveries._capture_rpc(
      session,
      {
        "delivery_id": delivery_id,
        "company_id": str(company_id),
        "invoice_id": str(invoice_id),
        "actor_user_id": user_id,
        "to": ["customer@example.com"],
        "cc": ["copy@example.com"],
        "bcc": ["archive@example.com"],
        "reply_to": "sender@example.com",
        "from_name": "Example AB",
        "subject": "Faktura F-1001",
        "body_text": "Exact plain text",
        "body_html": "<p>Exact HTML</p>",
        "document_id": str(document_id),
        "filename": "invoice.pdf",
        "content_type": "application/pdf",
        "sha256": SHA,
      },
    )
    assert captured == delivery_id

    finalized = await invoice_deliveries._finalize_rpc(
      session,
      delivery_id=delivery_id,
      company_id=company_id,
      actor_user_id=user_id,
      status="sent",
      provider="resend",
      message_id="provider-message-1",
      error_code=None,
    )
    assert finalized == delivery_id

    row = (await session.execute(text("SELECT status, bcc_addresses, body_text FROM invoice_deliveries WHERE id = :id"), {"id": delivery_id})).one()
    assert (row.status, row.bcc_addresses, row.body_text) == ("sent", ["archive@example.com"], "Exact plain text")

  async def test_records_a_resend_as_another_delivery_of_the_same_archived_pdf(self, session: AsyncSession) -> None:
    # crm#1339: "Skicka igen" emails the archived PDF again and records the send as a new delivery pointing at the same
    # document, through the same functions as the first send.
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    original, _ = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id)

    async def attempt(status: str) -> str:
      delivery_id = await invoice_deliveries.reserve_invoice_delivery(session, company_id=company_id, user_id=user_id, invoice_id=invoice_id)
      await invoice_deliveries._capture_rpc(
        session,
        {
          "delivery_id": delivery_id,
          "company_id": str(company_id),
          "invoice_id": str(invoice_id),
          "actor_user_id": user_id,
          "to": ["customer@example.com"],
          "cc": [],
          "bcc": [],
          "reply_to": "sender@example.com",
          "from_name": "Example AB",
          "subject": "Kopia: Faktura F-1001",
          "body_text": "Exact plain text",
          "body_html": "<p>Exact HTML</p>",
          "document_id": str(document_id),
          "filename": "invoice.pdf",
          "content_type": "application/pdf",
          "sha256": SHA,
        },
      )
      await invoice_deliveries._finalize_rpc(
        session,
        delivery_id=delivery_id,
        company_id=company_id,
        actor_user_id=user_id,
        status=status,
        provider="resend",
        message_id=f"provider-{uuid4()}" if status == "sent" else None,
        error_code="provider_failed" if status == "failed" else None,
      )
      return delivery_id

    failed = await attempt("failed")
    resend = await attempt("sent")

    rows = (
      await session.execute(text("SELECT id::text AS id, status, document_attachment_id FROM invoice_deliveries WHERE invoice_id = :i"), {"i": invoice_id})
    ).all()
    assert {r.id: (r.status, r.document_attachment_id) for r in rows} == {
      str(original): ("sent", document_id),
      failed: ("failed", None),
      resend: ("sent", document_id),
    }
    # The failed attempt released its reference only; the archived file the first delivery points at is still there.
    assert (await session.execute(text("SELECT count(*) FROM document_attachments WHERE id = :d"), {"d": document_id})).scalar_one() == 1

  async def test_rejects_server_delivery_writes_for_a_non_member_or_mismatched_tenant(self, session: AsyncSession) -> None:
    first = await seed_company(session)
    second = await seed_company(session)
    outsider_id = await insert_user(session)
    invoice_id = await insert_invoice(session, first.user_id, first.company_id)

    with pytest.raises(InvoiceDeliverySnapshotError, match=r"(?i)writable company member"):
      await invoice_deliveries.reserve_invoice_delivery(session, company_id=first.company_id, user_id=outsider_id, invoice_id=invoice_id)
    with pytest.raises(InvoiceDeliverySnapshotError, match=r"(?i)invoice not found"):
      await invoice_deliveries.reserve_invoice_delivery(session, company_id=second.company_id, user_id=second.user_id, invoice_id=invoice_id)

  async def test_reclaims_only_stale_payload_free_reservations_for_another_sender(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    other_user_id = await add_member(session, c.company_id, "admin")
    invoice_id = await insert_invoice(session, c.user_id, c.company_id)
    stale_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO invoice_deliveries (id, user_id, company_id, invoice_id, channel, status, created_at)
        VALUES (:id, :u, :c, :i, 'email', 'preparing', now() - interval '16 minutes')
      """),
      {"id": stale_id, "u": c.user_id, "c": c.company_id, "i": invoice_id},
    )

    result = await invoice_deliveries.reserve_invoice_delivery(session, company_id=c.company_id, user_id=other_user_id, invoice_id=invoice_id)
    assert result != str(stale_id)
    assert (await session.execute(text("SELECT id FROM invoice_deliveries WHERE id = :id"), {"id": stale_id})).all() == []

  async def test_restricts_fixed_invoice_email_recipient_settings_to_owners_and_admins(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    member_id = await add_member(session, c.company_id, "member")
    await session.execute(text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c)"), {"u": c.user_id, "c": c.company_id})
    update = text("""
      UPDATE company_settings SET invoice_email_bcc_addresses = ARRAY['archive@example.com']
      WHERE company_id = :c AND public.user_is_company_admin(company_id) RETURNING company_id
    """)

    async with as_user(session, member_id):
      member_update = (await session.execute(update, {"c": c.company_id})).all()
    assert len(member_update) == 0

    async with as_user(session, c.user_id):
      owner_update = (await session.execute(update, {"c": c.company_id})).all()
    assert len(owner_update) == 1

  async def test_reserves_one_preparing_attempt_and_promotes_it_to_the_exact_pending_payload(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id = uuid4()
    await session.execute(
      text("INSERT INTO invoice_deliveries (id, user_id, company_id, invoice_id, channel, status) VALUES (:id, :u, :c, :i, 'email', 'preparing')"),
      {"id": delivery_id, "u": user_id, "c": company_id, "i": invoice_id},
    )

    async with refused(session, r"(?i)duplicate key|unique constraint"):
      await session.execute(
        text("INSERT INTO invoice_deliveries (user_id, company_id, invoice_id, channel, status) VALUES (:u, :c, :i, 'email', 'preparing')"),
        {"u": user_id, "c": company_id, "i": invoice_id},
      )

    await session.execute(
      text("""
        UPDATE invoice_deliveries
           SET status = 'pending', to_addresses = ARRAY['customer@example.com'], subject = 'Faktura F-1001',
               body_text = 'Exact plain text', body_html = '<p>Exact HTML</p>', document_attachment_id = :d,
               attachment_filename = 'invoice.pdf', attachment_content_type = 'application/pdf', attachment_sha256 = :sha
         WHERE id = :id
      """),
      {"id": delivery_id, "d": document_id, "sha": SHA},
    )

    row = (await session.execute(text("SELECT status, retention_expires_at FROM invoice_deliveries WHERE id = :id"), {"id": delivery_id})).one()
    assert row.status == "pending"
    assert row.retention_expires_at.isoformat()[:10] == "2034-01-01"

    next_reservation_id = await invoice_deliveries.reserve_invoice_delivery(session, company_id=company_id, user_id=user_id, invoice_id=invoice_id)
    states = {
      (str(r.id), r.status)
      for r in await session.execute(
        text("SELECT id, status FROM invoice_deliveries WHERE company_id = :c AND invoice_id = :i ORDER BY created_at"), {"c": company_id, "i": invoice_id}
      )
    }
    assert {(str(delivery_id), "pending"), (next_reservation_id, "preparing")} <= states
    assert next_reservation_id != str(delivery_id)

  async def test_allows_a_failed_attempt_to_release_and_delete_its_unsent_pdf(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id = await insert_pending_email_delivery(session, user_id, company_id, invoice_id, document_id)

    await session.execute(
      text("""
        UPDATE invoice_deliveries SET status = 'failed', failed_at = now(), error_code = 'provider_failed', document_attachment_id = NULL
        WHERE id = :id
      """),
      {"id": delivery_id},
    )
    await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": document_id})

    assert (await session.execute(text("SELECT id FROM document_attachments WHERE id = :id"), {"id": document_id})).all() == []

  async def test_redacts_expired_delivery_pii_and_keeps_metadata_only_audit_state(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id = await insert_pending_email_delivery(session, user_id, company_id, invoice_id, document_id, retention_expires_at=date(2000, 1, 1))
    await mark_sent(session, delivery_id)

    await redact_expired_invoice_delivery_pii(session)

    row = (
      await session.execute(
        text("""
          SELECT to_addresses, cc_addresses, bcc_addresses, body_text, subject, provider_message_id, attachment_filename,
                 attachment_sha256, pii_redacted_at
          FROM invoice_deliveries WHERE id = :id
        """),
        {"id": delivery_id},
      )
    ).one()
    assert (row.to_addresses, row.cc_addresses, row.bcc_addresses) == ([], [], [])
    assert (row.body_text, row.subject, row.provider_message_id, row.attachment_filename, row.attachment_sha256) == (None, None, None, None, None)
    assert row.pii_redacted_at is not None

    # The test's statements share one transaction (one created_at), so every audit row of the delivery is checked
    # where the TS took the latest.
    audits = (
      await session.execute(
        text("SELECT new_state FROM audit_log WHERE table_name = 'invoice_deliveries' AND record_id = :id ORDER BY created_at DESC"), {"id": delivery_id}
      )
    ).all()
    assert audits
    for audit in audits:
      assert "body_text" not in (audit.new_state or {})
      assert "to_addresses" not in (audit.new_state or {})

  async def test_the_daily_cron_actor_runs_the_redaction(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not in the TS suite: the pg_cron job `SELECT public.redact_expired_invoice_delivery_pii()` is the
    invoices.redact_expired_delivery_pii actor, its sessions here the test session."""

    @asynccontextmanager
    async def session_maker() -> AsyncIterator[AsyncSession]:
      yield session

    async def no_op() -> None:
      return None

    monkeypatch.setattr(invoice_jobs, "AsyncSessionMaker", session_maker)
    monkeypatch.setattr(session, "commit", no_op)
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    expired, _ = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id, retention_expires_at=date(2000, 1, 1))
    kept, _ = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id)

    assert await invoice_jobs.run_invoice_delivery_pii_redaction() >= 1

    redacted = dict(
      (await session.execute(text("SELECT id, pii_redacted_at IS NOT NULL FROM invoice_deliveries WHERE id IN (:a, :b)"), {"a": expired, "b": kept})).all()
    )
    assert redacted == {expired: True, kept: False}

  async def test_uses_restrictive_parent_foreign_keys_for_immutable_delivery_evidence(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT conname, confdeltype::text AS confdeltype FROM pg_constraint
          WHERE conrelid = 'public.invoice_deliveries'::regclass
            AND conname IN ('invoice_deliveries_company_id_fkey', 'invoice_deliveries_user_id_fkey')
          ORDER BY conname
        """)
      )
    ).all()
    assert [(r.conname, r.confdeltype) for r in rows] == [("invoice_deliveries_company_id_fkey", "r"), ("invoice_deliveries_user_id_fkey", "r")]


# ── invoice_deliveries.pg: provider delivery outcome ────────────────────────────────────────────────────────────


async def recipient_statuses(session: AsyncSession, delivery_id: UUID) -> Any:
  return (await session.execute(text("SELECT provider_recipient_statuses FROM invoice_deliveries WHERE id = :id"), {"id": delivery_id})).scalar_one()


async def provider_status(session: AsyncSession, delivery_id: UUID) -> Any:
  return (await session.execute(text("SELECT provider_status FROM invoice_deliveries WHERE id = :id"), {"id": delivery_id})).scalar_one()


class TestProviderDeliveryOutcome:
  @pytest.mark.needs_stub(PROVIDER_STUB)
  async def test_tracks_independent_to_and_cc_outcomes_on_one_provider_message(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id, message_id = await insert_sent_email_delivery(
      session,
      user_id,
      company_id,
      invoice_id,
      document_id,
      to_addresses=["primary@example.com", "secondary@example.com"],
      cc_addresses=["copy@example.org"],
    )

    await sie_service.apply_invoice_delivery_provider_event(
      session, "resend", message_id, "delivered", ts("2026-08-03T08:00:00Z"), None, ["secondary@example.com", "COPY@example.org"]
    )
    await sie_service.apply_invoice_delivery_provider_event(
      session, "resend", message_id, "bounced", ts("2026-08-03T08:01:00Z"), "Mailbox unavailable", ["primary@example.com"]
    )

    assert await provider_status(session, delivery_id) == "bounced"
    statuses = await recipient_statuses(session, delivery_id)
    assert statuses["to:1"]["status"] == "bounced"
    assert statuses["to:2"]["status"] == "delivered"
    assert statuses["cc:1"]["status"] == "delivered"
    assert sorted(statuses) == ["cc:1", "to:1", "to:2"]

  @pytest.mark.needs_stub(PROVIDER_STUB)
  async def test_never_downgrades_one_recipient_on_late_or_repeated_reports(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id, message_id = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id)

    for status, occurred_at in (("bounced", "2026-08-03T08:02:00Z"), ("delivered", "2026-08-03T08:03:00Z"), ("bounced", "2026-08-03T08:01:00Z")):
      await sie_service.apply_invoice_delivery_provider_event(session, "resend", message_id, status, ts(occurred_at), None, ["customer@example.com"])

    statuses = await recipient_statuses(session, delivery_id)
    assert statuses["to:1"]["status"] == "bounced"
    assert statuses["to:1"]["status_at"] == "2026-08-03T08:02:00+00:00"

  @pytest.mark.needs_stub(PROVIDER_STUB)
  async def test_keeps_unknown_and_bcc_recipients_out_of_visible_recipient_state(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    member_id = await add_member(session, company_id, "member")
    _, message_id = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id, bcc_addresses=["archive.secret@example.net"])

    await sie_service.apply_invoice_delivery_provider_event(
      session, "resend", message_id, "bounced", datetime.now(UTC), None, ["archive.secret@example.net", "unknown@example.org"]
    )

    async with as_user(session, member_id):
      summary = await list_invoice_delivery_summaries(session, company_id, invoice_id)
    assert {k: summary[0][k] for k in ("provider_status", "provider_recipient_statuses")} == {
      "provider_status": "bounced",
      "provider_recipient_statuses": {},
    }
    assert "archive.secret" not in repr(summary[0])

  @pytest.mark.needs_stub("api.sie.service.apply_invoice_delivery_provider_status")
  async def test_records_the_provider_outcome_on_a_sent_email_and_keeps_the_rest_locked(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id, message_id = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id)
    detail = "550 5.1.1 <customer@example.com>: Recipient address rejected"

    applied = await sie_service.apply_invoice_delivery_provider_status(session, "resend", message_id, "bounced", ts("2026-07-24T08:00:00Z"), detail)
    assert applied == delivery_id

    row = (
      await session.execute(
        text("SELECT provider_status, provider_status_detail, body_text, subject FROM invoice_deliveries WHERE id = :id"), {"id": delivery_id}
      )
    ).one()
    assert tuple(row) == ("bounced", detail, "Exact plain text", "Faktura F-1001")

  @pytest.mark.needs_stub("api.sie.service.apply_invoice_delivery_provider_status")
  async def test_never_downgrades_an_observed_failure_on_a_late_or_repeated_report(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id, message_id = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id)

    async def apply(status: str, occurred_at: str) -> None:
      await sie_service.apply_invoice_delivery_provider_status(session, "resend", message_id, status, ts(occurred_at), None)

    await apply("delayed", "2026-07-24T08:00:00Z")
    assert await provider_status(session, delivery_id) == "delayed"
    await apply("delivered", "2026-07-24T08:01:00Z")
    assert await provider_status(session, delivery_id) == "delivered"
    await apply("bounced", "2026-07-24T08:02:00Z")
    assert await provider_status(session, delivery_id) == "bounced"
    # Retried and out-of-order events must not undo the bounce.
    await apply("delayed", "2026-07-24T08:03:00Z")
    await apply("delivered", "2026-07-24T08:04:00Z")
    assert await provider_status(session, delivery_id) == "bounced"

  @pytest.mark.needs_stub("api.sie.service.apply_invoice_delivery_provider_status")
  async def test_ignores_reports_for_messages_that_are_not_tracked_invoice_deliveries(self, session: AsyncSession) -> None:
    await seed_company(session)
    assert await sie_service.apply_invoice_delivery_provider_status(session, "resend", "payslip-message-id", "delivered", datetime.now(UTC), None) is None

  @pytest.mark.needs_stub("api.sie.service.apply_invoice_delivery_provider_status")
  async def test_rejects_an_unsupported_outcome(self, session: AsyncSession) -> None:
    # The member's `permission denied` half asserted an EXECUTE grant (no client database role, PLAN 4.1 step 4).
    with pytest.raises(RpcError, match=r"(?i)unsupported invoice delivery provider status"):
      await sie_service.apply_invoice_delivery_provider_status(session, "resend", "msg-1", "opened", datetime.now(UTC), None)

  async def test_blocks_a_provider_outcome_from_smuggling_in_other_changes(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id, _ = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id)

    async with refused(session, r"(?i)terminal invoice delivery.*immutable"):
      await session.execute(
        text("UPDATE invoice_deliveries SET provider_status = 'delivered', provider_status_at = now(), subject = 'tampered' WHERE id = :id"),
        {"id": delivery_id},
      )
    for statuses in (
      "jsonb_build_object('to:1', jsonb_build_object('status', 'delivered', 'status_at', now()), 'bcc:1', jsonb_build_object('status', 'bounced', 'status_at', now()))",  # noqa: E501
      "jsonb_build_object('to:999', jsonb_build_object('status', 'delivered', 'status_at', now()))",
      "jsonb_build_object('to:1', jsonb_build_object('status', 'delivered', 'status_at', now(), 'unexpected', 'not allowed'))",
    ):
      async with refused(session, r"(?i)invoice_deliveries_recipient_statuses_shape"):
        await session.execute(
          text(f"""
            UPDATE invoice_deliveries SET provider_status = 'delivered', provider_status_at = now(), provider_recipient_statuses = {statuses}
            WHERE id = :id
          """),
          {"id": delivery_id},
        )

    await session.execute(text("UPDATE invoice_deliveries SET provider_status = 'bounced', provider_status_at = now() WHERE id = :id"), {"id": delivery_id})

    async with refused(session, r"(?i)terminal invoice delivery.*immutable"):
      await session.execute(
        text("UPDATE invoice_deliveries SET provider_status = NULL, provider_status_at = NULL, provider_status_detail = NULL WHERE id = :id"),
        {"id": delivery_id},
      )

  async def test_refuses_a_provider_outcome_before_the_send_is_terminal(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id = await insert_pending_email_delivery(session, user_id, company_id, invoice_id, document_id)

    async with refused(session, r"(?i)invoice delivery payload is immutable"):
      await session.execute(
        text("""
          UPDATE invoice_deliveries SET status = 'sent', sent_at = now(), provider_status = 'delivered', provider_status_at = now()
          WHERE id = :id
        """),
        {"id": delivery_id},
      )

  async def test_redacts_provider_recipient_details_with_the_rest_of_the_expired_pii(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    delivery_id, _ = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id, retention_expires_at=date(2000, 1, 1))
    await session.execute(
      text("""
        UPDATE invoice_deliveries
           SET provider_status = 'bounced', provider_status_at = now(),
               provider_status_detail = '550 5.1.1 <customer@example.com> rejected',
               provider_recipient_statuses = jsonb_build_object('to:1', jsonb_build_object('status', 'bounced', 'status_at', now()))
         WHERE id = :id
      """),
      {"id": delivery_id},
    )

    await redact_expired_invoice_delivery_pii(session)

    row = (
      await session.execute(
        text("SELECT provider_status, provider_status_detail, provider_recipient_statuses, pii_redacted_at FROM invoice_deliveries WHERE id = :id"),
        {"id": delivery_id},
      )
    ).one()
    assert row.provider_status == "bounced"
    assert row.provider_status_detail is None
    assert row.provider_recipient_statuses == {}
    assert row.pii_redacted_at is not None

  async def test_masks_recipient_addresses_quoted_in_the_reason_text_of_a_summary(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id, document_id = await seed_delivery_parts(session)
    member_id = await add_member(session, company_id, "member")
    delivery_id, _ = await insert_sent_email_delivery(session, user_id, company_id, invoice_id, document_id)
    await session.execute(
      text("""
        UPDATE invoice_deliveries
           SET provider_status = 'bounced', provider_status_at = now(), provider_status_detail = '550 5.1.1 <customer@example.com> unknown'
         WHERE id = :id
      """),
      {"id": delivery_id},
    )

    async with as_user(session, member_id):
      summary = await list_invoice_delivery_summaries(session, company_id, invoice_id)

    assert {k: summary[0][k] for k in ("id", "provider_status", "provider_status_detail")} == {
      "id": str(delivery_id),
      "provider_status": "bounced",
      "provider_status_detail": "550 5.1.1 <***@example.com> unknown",
    }
