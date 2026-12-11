"""Port of tests/pg/prod-drift-leftovers.pg.test.ts (20261012100600_prod_drift_leftovers.sql).

The schema a fresh replay builds must be the schema production runs, for the objects that had drifted:

- run: the two prod-only functions are gone (create_invoice_with_items, update_reconciliation_session_counts), and
  block_document_deletion() is production's version: SECURITY DEFINER with search_path pinned to public, an audit row
  for every unlinked or draft-linked document it lets through, a document on a posted voucher still refused.
- dropped (PLAN 4.1 step 4): the three oauth_used_codes cases. They assert grants to the anon, authenticated and
  service_role roles and row level security, none of which Fortknox has (test_db_baseline asserts no RLS is left).
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import (
  Seeded,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def attach_document(session: AsyncSession, s: Seeded, journal_entry_id: UUID | None, file_name: str) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, journal_entry_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
      VALUES (:id, :u, :c, :je, :name, 'application/pdf', 1024, :path, :sha, 'file_upload')
    """),
    {
      "id": document_id,
      "u": s.user_id,
      "c": s.company_id,
      "je": journal_entry_id,
      "name": file_name,
      "path": f"documents/{s.company_id}/{document_id}.pdf",
      "sha": uuid4().hex.ljust(64, "0"),
    },
  )
  return document_id


async def guard_audit_rows(session: AsyncSession, document_id: UUID) -> list[dict[str, str | None]]:
  # write_audit_log() also logs every insert and delete of the row with its generic descriptions; only the guard's own
  # rows are asserted here.
  rows = await session.execute(
    text("""
      SELECT user_id::text, company_id::text, action, description, old_state->>'id' AS old_state_id
        FROM audit_log
       WHERE table_name = 'document_attachments'
         AND record_id = :id
         AND description NOT IN ('Created document_attachments record',
                                 'Updated document_attachments record',
                                 'Deleted document_attachments record')
       ORDER BY created_at
    """),
    {"id": document_id},
  )
  return [dict(r) for r in rows.mappings()]


async def document_exists(session: AsyncSession, document_id: UUID) -> bool:
  return await scalar(session, "SELECT 1 FROM document_attachments WHERE id = :id", id=document_id) == 1


async def delete_document(session: AsyncSession, document_id: UUID) -> None:
  await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": document_id})


class TestDroppedFunctions:
  @pytest.mark.parametrize("name", ["create_invoice_with_items", "update_reconciliation_session_counts"])
  async def test_does_not_exist_under_any_signature(self, session: AsyncSession, name: str) -> None:
    rows = await session.execute(
      text("""
        SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'public' AND p.proname = :name
      """),
      {"name": name},
    )
    assert list(rows.scalars()) == []


class TestBlockDocumentDeletion:
  async def test_is_security_definer_with_search_path_pinned_to_public(self, session: AsyncSession) -> None:
    row = (await session.execute(text("SELECT prosecdef, proconfig FROM pg_proc WHERE oid = 'public.block_document_deletion()'::regprocedure"))).one()
    assert (row.prosecdef, row.proconfig) == (True, ["search_path=public"])

  async def test_audits_the_deletion_of_an_unlinked_document_and_lets_it_through(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    document_id = await attach_document(session, s, None, "kvitto-unlinked.pdf")

    await delete_document(session, document_id)

    assert await document_exists(session, document_id) is False
    assert await guard_audit_rows(session, document_id) == [
      {
        "user_id": str(s.user_id),
        "company_id": str(s.company_id),
        "action": "DELETE",
        "description": 'Deleted unlinked document "kvitto-unlinked.pdf"',
        "old_state_id": str(document_id),
      }
    ]

  async def test_audits_the_deletion_of_a_document_linked_to_a_draft_entry_and_lets_it_through(self, session: AsyncSession) -> None:
    # Inside the 7-year window the retention check refuses a draft-linked document too, so the let-through branch
    # needs a period that ended more than seven years ago.
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id, "owner")
    fiscal_period_id = await insert_fiscal_period(session, user_id, company_id, name="2018", period_start=date(2018, 1, 1), period_end=date(2018, 12, 31))
    s = Seeded(user_id, company_id, fiscal_period_id)
    entry_id = await insert_draft_journal_entry(session, s, entry_date=date(2018, 6, 1))
    document_id = await attach_document(session, s, entry_id, "kvitto-draft.pdf")

    await delete_document(session, document_id)

    assert await document_exists(session, document_id) is False
    assert await guard_audit_rows(session, document_id) == [
      {
        "user_id": str(user_id),
        "company_id": str(company_id),
        "action": "DELETE",
        "description": f'Deleted document "kvitto-draft.pdf" linked to draft entry {entry_id}',
        "old_state_id": str(document_id),
      }
    ]

  async def test_still_refuses_to_delete_a_document_linked_to_a_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    document_id = await attach_document(session, s, entry_id, "kvitto-posted.pdf")

    async with refused(session, "Cannot delete document linked to a posted journal entry"):
      await delete_document(session, document_id)

    assert await document_exists(session, document_id) is True
    # The refusal's own audit row rolls back with the failed statement.
    assert await guard_audit_rows(session, document_id) == []
