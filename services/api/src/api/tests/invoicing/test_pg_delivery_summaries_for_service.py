"""Port of tests/pg/invoice-delivery-summaries-service.pg.test.ts (10 cases): list_invoice_delivery_summaries_for_service,
the MCP server's sibling of list_invoice_delivery_summaries, ported into api.invoices.delivery_summaries.

`runAsServiceRole` is a session without an acting user, or a machine actor's (the trusted server path); `withUserContext` is `as_user`.
Two cases have no counterpart and are dropped (DECISIONS invoicing.tests.01): the definition contract (SECURITY
DEFINER, STABLE, search_path, EXECUTE grants) describes a SQL function that is now Python, and "a caller without
service-role claims even when EXECUTE succeeds" was the bare superuser pool, which here IS the user-less service path.
The authenticated-session refusal, which Accounted made at the privilege layer, is the function's own 42501.
A colleague's send: the table half of that case (invoice_deliveries_select shows a member only their own sends) has no
counterpart, as there is no client database role (PLAN 4.1 step 4); the session reader's answer is the port's.
"""

import json
from uuid import UUID, uuid4

import pytest
from api.common.db import ActorType, DBContext, set_session_context
from api.documents.repository import RpcError as DocumentsRpcError
from api.documents.service import latest_sent_invoice_delivery_document
from api.invoices.delivery_summaries import list_invoice_delivery_summaries, list_invoice_delivery_summaries_for_service
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, seed_company, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_SHAPE = [
  "id",
  "channel",
  "status",
  "to_addresses",
  "cc_addresses",
  "provider",
  "provider_status",
  "provider_status_at",
  "provider_status_detail",
  "provider_recipient_statuses",
  "error_code",
  "document_attachment_id",
  "attachment_filename",
  "sent_at",
  "failed_at",
  "created_at",
]


class Seeded:
  def __init__(self, company_id: UUID, user_id: UUID, invoice_id: UUID, delivery_id: UUID) -> None:
    self.company_id = company_id
    self.user_id = user_id
    self.invoice_id = invoice_id
    self.delivery_id = delivery_id


async def seed_sent_delivery_with_bounce(session: AsyncSession) -> Seeded:
  """A sent email delivery the provider bounced, with SECRET markers in the payload and BCC so a leak shows."""
  a = await seed_company(session)
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, invoice_number, invoice_date, due_date, status, currency, total)
      VALUES (:id, :u, :c, :n, '2026-06-01', '2026-07-01', 'sent', 'SEK', 1250)
    """),
    {"id": invoice_id, "u": a.user_id, "c": a.company_id, "n": f"F-{str(invoice_id)[:8]}"},
  )
  attachment_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, sha256_hash)
      VALUES (:id, :u, :c, :path, 'faktura-1042.pdf', :sha)
    """),
    {"id": attachment_id, "u": a.user_id, "c": a.company_id, "path": f"test/{attachment_id}.pdf", "sha": attachment_id.hex.ljust(64, "0")},
  )
  delivery_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoice_deliveries
        (id, company_id, user_id, invoice_id, channel, status, to_addresses, cc_addresses, bcc_addresses, from_name, subject,
         body_text, body_html, provider, provider_message_id, document_attachment_id, attachment_filename, attachment_content_type,
         attachment_sha256, sent_at, provider_status, provider_status_at, provider_status_detail)
      VALUES (:id, :c, :u, :i, 'email', 'sent', :to, :cc, :bcc, 'Test AB', 'Faktura F-1042',
              'SECRET-BODY-TEXT', '<p>SECRET-BODY-HTML</p>', 'resend', :msg, :doc, 'faktura-1042.pdf', 'application/pdf',
              :sha, now(), 'bounced', now(), :detail)
    """),
    {
      "id": delivery_id,
      "c": a.company_id,
      "u": a.user_id,
      "i": invoice_id,
      "to": ["kund.betalare@example.com"],
      "cc": ["ekonomi.kopia@example.org"],
      "bcc": ["dold.kopia@example.net"],
      "msg": f"msg-{delivery_id}",
      "doc": attachment_id,
      "sha": delivery_id.hex.ljust(64, "0"),
      "detail": "smtp; 550 5.1.1 kund.betalare@example.com recipient rejected",
    },
  )
  return Seeded(a.company_id, a.user_id, invoice_id, delivery_id)


class TestAuthorization:
  async def test_rejects_an_authenticated_session(self, session: AsyncSession) -> None:
    seeded = await seed_sent_delivery_with_bounce(session)
    with pytest.raises(RpcError, match="service role") as raised:
      async with as_user(session, seeded.user_id):
        await list_invoice_delivery_summaries_for_service(session, seeded.company_id, seeded.user_id, seeded.invoice_id)
    assert raised.value.code == "42501"

  async def test_rejects_a_user_id_that_is_not_a_member_of_the_company(self, session: AsyncSession) -> None:
    seeded = await seed_sent_delivery_with_bounce(session)
    outsider = await seed_company(session)
    with pytest.raises(RpcError, match="not a company member") as raised:
      await list_invoice_delivery_summaries_for_service(session, seeded.company_id, outsider.user_id, seeded.invoice_id)
    assert raised.value.code == "42501"

  @pytest.mark.parametrize("actor", ["api_key", "mcp_oauth"])
  async def test_serves_a_machine_actor_only_in_a_members_name(self, session: AsyncSession, actor: ActorType) -> None:
    seeded = await seed_sent_delivery_with_bounce(session)
    outsider = await seed_company(session)
    await set_session_context(session, DBContext(user_id=seeded.user_id, company_id=seeded.company_id, actor_type=actor))
    rows = await list_invoice_delivery_summaries_for_service(session, seeded.company_id, seeded.user_id, seeded.invoice_id)
    assert [r["id"] for r in rows] == [str(seeded.delivery_id)]
    with pytest.raises(RpcError, match="not a company member") as raised:
      await list_invoice_delivery_summaries_for_service(session, seeded.company_id, outsider.user_id, seeded.invoice_id)
    assert raised.value.code == "42501"

  async def test_rejects_a_null_user_id(self, session: AsyncSession) -> None:
    seeded = await seed_sent_delivery_with_bounce(session)
    with pytest.raises(RpcError, match="not a company member"):
      await list_invoice_delivery_summaries_for_service(session, seeded.company_id, None, seeded.invoice_id)


class TestMaskedResult:
  async def test_returns_the_bounce_with_masked_recipients_and_reason_and_no_payload_columns(self, session: AsyncSession) -> None:
    seeded = await seed_sent_delivery_with_bounce(session)

    rows = await list_invoice_delivery_summaries_for_service(session, seeded.company_id, seeded.user_id, seeded.invoice_id)

    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == str(seeded.delivery_id)
    assert (row["channel"], row["status"], row["provider"], row["provider_status"]) == ("email", "sent", "resend", "bounced")
    assert row["provider_status_at"] is not None
    assert row["provider_recipient_statuses"] == {}
    assert row["attachment_filename"] == "faktura-1042.pdf"
    assert row["sent_at"] is not None
    assert row["failed_at"] is None
    # Recipients masked to ***@domain, in order; the provider reason keeps the diagnostic but masks the local part.
    assert row["to_addresses"] == ["***@example.com"]
    assert row["cc_addresses"] == ["***@example.org"]
    assert row["provider_status_detail"] == "smtp; 550 5.1.1 ***@example.com recipient rejected"
    # Exactly the sibling's masked shape: the payload and BCC columns are absent by construction, not filtered.
    assert sorted(row) == sorted(_SHAPE)
    serialized = json.dumps(rows, default=str)
    for secret in ("SECRET-BODY-TEXT", "SECRET-BODY-HTML", "dold.kopia", "kund.betalare"):
      assert secret not in serialized

  async def test_serves_every_company_member_including_viewers_and_excludes_preparing_rows(self, session: AsyncSession) -> None:
    seeded = await seed_sent_delivery_with_bounce(session)
    # A crashed-render reservation: payload-free and must stay invisible.
    await session.execute(
      text("INSERT INTO invoice_deliveries (company_id, user_id, invoice_id, channel, status) VALUES (:c, :u, :i, 'email', 'preparing')"),
      {"c": seeded.company_id, "u": seeded.user_id, "i": seeded.invoice_id},
    )
    viewer = await insert_user(session)
    await insert_company_member(session, seeded.company_id, viewer, "viewer")

    rows = await list_invoice_delivery_summaries_for_service(session, seeded.company_id, viewer, seeded.invoice_id)

    assert [(r["id"], r["status"]) for r in rows] == [(str(seeded.delivery_id), "sent")]

  async def test_returns_nothing_for_another_companys_invoice_id(self, session: AsyncSession) -> None:
    seeded = await seed_sent_delivery_with_bounce(session)
    other = await seed_sent_delivery_with_bounce(session)
    # A member of company A probing with company A but company B's invoice: the conjunction yields nothing.
    assert await list_invoice_delivery_summaries_for_service(session, seeded.company_id, seeded.user_id, other.invoice_id) == []


async def emailed_document(session: AsyncSession, seeded: Seeded) -> str:
  return str((await session.execute(text("SELECT document_attachment_id FROM invoice_deliveries WHERE id = :id"), {"id": seeded.delivery_id})).scalar_one())


class TestTheDeferredBokforStepOnTheServiceRole:
  async def test_is_refused_by_the_session_readers_and_served_the_emailed_file_by_the_sibling(self, session: AsyncSession) -> None:
    seeded = await seed_sent_delivery_with_bounce(session)
    with pytest.raises(RpcError) as raised:
      await list_invoice_delivery_summaries(session, seeded.company_id, seeded.invoice_id)
    assert raised.value.code == "42501"
    # The document reader takes its user as an argument: one who is no member stands for the service role's none.
    with pytest.raises(DocumentsRpcError) as raised_document:
      await latest_sent_invoice_delivery_document(session, uuid4(), seeded.company_id, seeded.invoice_id)
    assert raised_document.value.code == "42501"

    [row] = await list_invoice_delivery_summaries_for_service(session, seeded.company_id, seeded.user_id, seeded.invoice_id)
    assert (row["status"], row["document_attachment_id"]) == ("sent", await emailed_document(session, seeded))
    assert row["sent_at"] is not None


class TestAColleaguesSendInAMembersSession:
  async def test_is_served_by_the_session_reader(self, session: AsyncSession) -> None:
    seeded = await seed_sent_delivery_with_bounce(session)
    colleague = await insert_user(session)
    await insert_company_member(session, seeded.company_id, colleague, "admin")
    await set_active_company(session, colleague, seeded.company_id)
    async with as_user(session, colleague):
      [row] = await list_invoice_delivery_summaries(session, seeded.company_id, seeded.invoice_id)
    assert (row["status"], row["document_attachment_id"]) == ("sent", await emailed_document(session, seeded))
    assert row["sent_at"] is not None
