"""Port of tests/pg/account-reconciliation-attachments.pg.test.ts (migration 20260824200000).

The append-only freeze trigger (only the removal stamp may change, and only once), the no-delete trigger, and the
account_key / sha256 / removal-pair CHECKs are kept SQL and tested as they are. Accounted's RLS (PLAN 4.1 step 4) is
the company scope here: members read through `company_scope`, strangers see nothing. The INSERT policy (writer role,
uploaded_by = the caller) moves to reconciliation's port of insertAttachmentRow, so those cases wait for that stub.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.documents import AccountReconciliationAttachment
from api.reconciliation.service import insert_attachment_row
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SHA = "ab" * 32


async def insert_attachment(
  session: AsyncSession, company_id: UUID, uploaded_by: UUID, *, account_key: str = "manual:2350", storage_path: str | None = None
) -> UUID:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO account_reconciliation_attachments
        (id, company_id, account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256, uploaded_by)
      VALUES (:id, :c, :key, '2026-12-31', 'kontoutdrag.pdf', 'application/pdf', 1234, 'documents', :path, :sha, :u)
    """),
    {
      "id": row_id,
      "c": company_id,
      "key": account_key,
      "path": storage_path or f"documents/{company_id}/reconciliation/manual_2350/2026-12-31/{row_id}_kontoutdrag.pdf",
      "sha": SHA,
      "u": uploaded_by,
    },
  )
  return row_id


def attachment_input(company_id: UUID, uploaded_by: UUID, name: str) -> dict[str, Any]:
  return {
    "account_key": "skattekonto",
    "through_date": "2026-12-31",
    "file_name": "x.pdf",
    "mime_type": "application/pdf",
    "size_bytes": 1,
    "storage_bucket": "documents",
    "storage_path": f"documents/{company_id}/reconciliation/skattekonto/2026-12-31/{uuid4()}_{name}.pdf",
    "sha256": SHA,
    "note": None,
    "uploaded_by": str(uploaded_by),
  }


async def visible(session: AsyncSession, row_id: UUID) -> int:
  query = select(AccountReconciliationAttachment.id).where(AccountReconciliationAttachment.id == row_id)
  return len((await session.execute(query)).all())


class TestAccountReconciliationAttachmentsAccess:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_attachment(session, s.company_id, s.user_id)
    stranger = await seed_company(session)

    async with company_scope(session, s.user_id, s.company_id):
      assert await visible(session, row_id) == 1
    async with company_scope(session, stranger.user_id, s.company_id):
      assert await visible(session, row_id) == 0

  @pytest.mark.needs_stub("api.reconciliation.service.insert_attachment_row")
  async def test_lets_viewers_read_but_not_attach(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_attachment(session, s.company_id, s.user_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")

    async with company_scope(session, viewer, s.company_id):
      assert await visible(session, row_id) == 1
      with pytest.raises(Exception, match="Kunde inte spara underlag"):
        await insert_attachment_row(session, s.company_id, attachment_input(s.company_id, viewer, "x"))

  @pytest.mark.needs_stub("api.reconciliation.service.insert_attachment_row")
  async def test_lets_members_attach_as_themselves_but_not_as_someone_else(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")

    async with company_scope(session, member, s.company_id):
      inserted = await insert_attachment_row(session, s.company_id, attachment_input(s.company_id, member, "x"))
      assert inserted["id"]
      with pytest.raises(Exception, match="Kunde inte spara underlag"):
        await insert_attachment_row(session, s.company_id, attachment_input(s.company_id, s.user_id, "y"))

  async def test_has_no_delete_path_the_no_delete_trigger_refuses_everyone(self, session: AsyncSession) -> None:
    """Accounted's member DELETE matched no policy (0 rows); here nothing filters it, so the BFL 7 kap. retention
    trigger answers the member as it answers the superuser."""
    s = await seed_company(session)
    row_id = await insert_attachment(session, s.company_id, s.user_id)

    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, "(?i)never deleted"):
        await session.execute(text("DELETE FROM account_reconciliation_attachments WHERE id = :id"), {"id": row_id})
    async with refused(session, "(?i)never deleted"):
      await session.execute(text("DELETE FROM account_reconciliation_attachments WHERE id = :id"), {"id": row_id})
    assert await visible(session, row_id) == 1


class TestAccountReconciliationAttachmentsAppendOnly:
  async def test_lets_a_member_stamp_removal_once_and_freezes_everything_else(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_attachment(session, s.company_id, s.user_id)

    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, "(?i)append-only"):
        await session.execute(text("UPDATE account_reconciliation_attachments SET note = 'ändrad' WHERE id = :id"), {"id": row_id})
      async with refused(session, "(?i)append-only"):
        await session.execute(text("UPDATE account_reconciliation_attachments SET storage_path = 'documents/x' WHERE id = :id"), {"id": row_id})

      # Accounted's withUserContext rolled the member's stamp back: a savepoint rolled back here.
      stamp = await session.begin_nested()
      stamped = await session.execute(
        text("""
          UPDATE account_reconciliation_attachments SET removed_at = now(), removed_by = :u, removed_reason = 'fel fil'
          WHERE id = :id RETURNING removed_at
        """),
        {"id": row_id, "u": s.user_id},
      )
      assert len(stamped.all()) == 1
      await stamp.rollback()

    # Stamp for real to test finality.
    await session.execute(
      text("UPDATE account_reconciliation_attachments SET removed_at = now(), removed_by = :u, removed_reason = 'fel fil' WHERE id = :id"),
      {"id": row_id, "u": s.user_id},
    )
    # The stamp itself is final: no restore, no re-stamp.
    async with refused(session, "(?i)cannot be restored"):
      await session.execute(
        text("UPDATE account_reconciliation_attachments SET removed_at = NULL, removed_by = NULL, removed_reason = NULL WHERE id = :id"), {"id": row_id}
      )

  async def test_rejects_a_malformed_account_key_a_bad_hash_and_a_half_removal_stamp(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "(?i)account_key"):
      await insert_attachment(session, s.company_id, s.user_id, account_key="1930")
    async with refused(session, "(?i)sha256"):
      await session.execute(
        text("""
          INSERT INTO account_reconciliation_attachments
            (company_id, account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256, uploaded_by)
          VALUES (:c, 'skattekonto', '2026-12-31', 'x.pdf', 'application/pdf', 1, 'documents', :path, 'nothex', :u)
        """),
        {"c": s.company_id, "path": f"documents/{s.company_id}/reconciliation/skattekonto/2026-12-31/{uuid4()}_x.pdf", "u": s.user_id},
      )
    row_id = await insert_attachment(session, s.company_id, s.user_id)
    async with refused(session, "(?i)removal_pair"):
      await session.execute(text("UPDATE account_reconciliation_attachments SET removed_at = now() WHERE id = :id"), {"id": row_id})

  async def test_refuses_the_same_storage_object_twice(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    path = f"documents/{s.company_id}/reconciliation/skattekonto/2026-12-31/{uuid4()}_same.pdf"
    await insert_attachment(session, s.company_id, s.user_id, account_key="skattekonto", storage_path=path)
    async with refused(session, "(?i)storage_path_unique|duplicate key"):
      await insert_attachment(session, s.company_id, s.user_id, account_key="skattekonto", storage_path=path)
