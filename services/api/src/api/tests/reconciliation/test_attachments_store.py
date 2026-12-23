"""Port of src/lib/reconciliation/__tests__/attachments-store.test.ts (8 cases), against the migrated database instead
of a queued PostgREST double: the filters the TS asserted on the query builder are asserted through the rows they let
through. Plus the UPDATE policy's writer check on the removal stamp (stubs.csv: removeAttachment's cross-tenant
case)."""

import re
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.reconciliation import attachments_store as store
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SHA = "ab" * 32


async def insert_row(session: AsyncSession, s: Seeded, **overrides: Any) -> UUID:
  row_id = overrides.pop("id", uuid4())
  values = {
    "account_key": "manual:2350",
    "through_date": "2026-12-31",
    "file_name": "engagemangsbesked.pdf",
    "uploaded_at": "2027-01-10T08:00:00Z",
    **overrides,
  }
  await session.execute(
    text("""
      INSERT INTO account_reconciliation_attachments
        (id, company_id, account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256,
         uploaded_by, uploaded_at)
      VALUES (:id, :c, :key, CAST(CAST(:d AS text) AS date), :name, 'application/pdf', 12345, 'documents', :path, :sha, :u,
              CAST(CAST(:at AS text) AS timestamptz))
    """),
    {
      "id": row_id,
      "c": s.company_id,
      "key": values["account_key"],
      "d": values["through_date"],
      "name": values["file_name"],
      "path": f"documents/{s.company_id}/reconciliation/x/{row_id}.pdf",
      "sha": SHA,
      "u": s.user_id,
      "at": values["uploaded_at"],
    },
  )
  return row_id


async def stamp(session: AsyncSession, row_id: UUID, user_id: UUID) -> None:
  await session.execute(
    text("UPDATE account_reconciliation_attachments SET removed_at = '2027-01-11T08:00:00Z', removed_by = :u WHERE id = :id"),
    {"id": row_id, "u": user_id},
  )


class TestAttachmentsStore:
  async def test_lists_active_files_for_one_account_and_balansdag_coercing_size_to_a_number(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    a1 = await insert_row(session, s)
    # Filtered out: another account, another balansdag, another company, a removed file.
    await insert_row(session, s, account_key="skattekonto")
    await insert_row(session, s, through_date="2026-11-30")
    removed = await insert_row(session, s)
    await stamp(session, removed, s.user_id)
    other = await seed_company(session)
    await insert_row(session, other)

    rows = await store.list_attachment_rows(session, s.company_id, "manual:2350", "2026-12-31")
    assert [r["id"] for r in rows] == [str(a1)]
    assert rows[0]["size_bytes"] == 12345
    assert rows[0]["through_date"] == "2026-12-31"
    assert rows[0]["uploaded_at"] == "2027-01-10T08:00:00+00:00"

  async def test_includes_removed_rows_only_on_request(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_row(session, s)
    await stamp(session, row_id, s.user_id)
    rows = await store.list_attachment_rows(session, s.company_id, "manual:2350", "2026-12-31", include_removed=True)
    assert rows[0]["removed_at"] == "2027-01-11T08:00:00+00:00"
    assert await store.list_attachment_rows(session, s.company_id, "manual:2350", "2026-12-31") == []

  async def test_lists_a_date_range_for_the_parm(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    a1 = await insert_row(session, s)
    a2 = await insert_row(session, s, account_key="skattekonto")
    await insert_row(session, s, through_date="2025-12-31")
    await insert_row(session, s, through_date="2027-01-01")
    rows = await store.list_attachment_rows_in_range(session, s.company_id, "2026-01-01", "2026-12-31")
    # Ordered by account_key: 'manual:2350' before 'skattekonto'.
    assert [r["id"] for r in rows] == [str(a1), str(a2)]

  async def test_lists_every_file_of_a_range_past_the_old_page_in_a_stable_order(self, session: AsyncSession) -> None:
    """The TS paged past PostgREST's 1000 rows (and dropped its 2000-row limit); id breaks ties between files attached
    at the same moment."""
    s = await seed_company(session)
    ids = [uuid4() for _ in range(2002)]
    await session.execute(
      text("""
        INSERT INTO account_reconciliation_attachments
          (id, company_id, account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256, uploaded_by, uploaded_at)
        SELECT i, :c, 'manual:2350', DATE '2026-12-31', 'x.pdf', 'application/pdf', 1, 'documents',
               CAST(:folder AS text) || i || '.pdf', :sha, :u, TIMESTAMPTZ '2027-01-10T08:00:00Z'
          FROM unnest(CAST(:ids AS uuid[])) AS i
      """),
      {"ids": ids, "folder": f"documents/{s.company_id}/reconciliation/x/", "c": s.company_id, "sha": SHA, "u": s.user_id},
    )
    rows = await store.list_attachment_rows_in_range(session, s.company_id, "2026-01-01", "2026-12-31")
    assert [r["id"] for r in rows] == sorted(str(i) for i in ids)

  async def test_strips_bucket_and_path_from_the_public_shape(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_row(session, s)
    row = await store.get_attachment_row(session, s.company_id, "manual:2350", str(row_id))
    assert row is not None
    pub = store.to_public_attachment(row)
    assert "storage_path" not in pub
    assert "storage_bucket" not in pub
    assert pub["file_name"] == "engagemangsbesked.pdf"

  async def test_inserts_with_the_company_id_and_returns_the_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with company_scope(session, s.user_id, s.company_id):
      r = await store.insert_attachment_row(
        session,
        s.company_id,
        {
          "account_key": "manual:2350",
          "through_date": "2026-12-31",
          "file_name": "engagemangsbesked.pdf",
          "mime_type": "application/pdf",
          "size_bytes": 12345,
          "storage_bucket": "documents",
          "storage_path": f"documents/{s.company_id}/reconciliation/manual_2350/2026-12-31/a1.pdf",
          "sha256": SHA,
          "note": None,
          "uploaded_by": str(s.user_id),
        },
      )
    assert r["id"]
    stored = (
      await session.execute(text("SELECT company_id, account_key, uploaded_by FROM account_reconciliation_attachments WHERE id = :id"), {"id": r["id"]})
    ).one()
    assert (stored.company_id, stored.account_key, stored.uploaded_by) == (s.company_id, "manual:2350", s.user_id)

  async def test_stamps_removal_only_on_an_active_row_and_returns_none_otherwise(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_row(session, s)
    async with company_scope(session, s.user_id, s.company_id):
      stamped = await store.stamp_attachment_removed(session, s.company_id, str(row_id), removed_by=str(s.user_id), reason=None)
      assert stamped is not None
      assert stamped["removed_by"] == str(s.user_id)
      assert stamped["removed_reason"] is None
      assert stamped["removed_at"] is not None
      # new Date().toISOString(): the stamp has millisecond precision, never microseconds.
      assert re.search(r"\.\d{4,}", stamped["removed_at"]) is None, stamped["removed_at"]
      # Already removed: the `removed_at IS NULL` filter matches nothing.
      assert await store.stamp_attachment_removed(session, s.company_id, str(row_id), removed_by=str(s.user_id), reason=None) is None

  async def test_reads_one_row_by_id_within_the_account_scope(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_row(session, s)
    r = await store.get_attachment_row(session, s.company_id, "manual:2350", str(row_id))
    assert r is not None
    assert "reconciliation" in r["storage_path"]
    assert await store.get_attachment_row(session, s.company_id, "manual:2350", str(uuid4())) is None
    # Another account key does not reach the row.
    assert await store.get_attachment_row(session, s.company_id, "skattekonto", str(row_id)) is None


class TestAttachmentWritePolicies:
  """The INSERT/UPDATE policies of account_reconciliation_attachments as the store's writer checks."""

  async def test_a_viewer_or_a_stranger_cannot_stamp_removal(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_row(session, s)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    stranger = await seed_company(session)

    async with company_scope(session, viewer, s.company_id):
      assert await store.stamp_attachment_removed(session, s.company_id, str(row_id), removed_by=str(viewer), reason="x") is None
    async with company_scope(session, stranger.user_id, stranger.company_id):
      assert await store.stamp_attachment_removed(session, s.company_id, str(row_id), removed_by=str(stranger.user_id), reason="x") is None
    still = (await session.execute(text("SELECT removed_at FROM account_reconciliation_attachments WHERE id = :id"), {"id": row_id})).scalar_one()
    assert still is None

  async def test_a_stranger_cannot_insert_into_another_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    stranger = await seed_company(session)
    async with company_scope(session, stranger.user_id, stranger.company_id):
      with pytest.raises(Exception, match="Kunde inte spara underlag: new row violates row-level security policy"):
        await store.insert_attachment_row(
          session,
          s.company_id,
          {
            "account_key": "skattekonto",
            "through_date": "2026-12-31",
            "file_name": "x.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 1,
            "storage_bucket": "documents",
            "storage_path": f"documents/{s.company_id}/reconciliation/skattekonto/2026-12-31/{uuid4()}_x.pdf",
            "sha256": SHA,
            "note": None,
            "uploaded_by": str(stranger.user_id),
          },
        )

  async def test_a_refused_check_surfaces_as_the_ts_error(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with company_scope(session, s.user_id, s.company_id):
      with pytest.raises(Exception, match="Kunde inte spara underlag: .*sha256"):
        await store.insert_attachment_row(
          session,
          s.company_id,
          {
            "account_key": "skattekonto",
            "through_date": "2026-12-31",
            "file_name": "x.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 1,
            "storage_bucket": "documents",
            "storage_path": f"documents/{s.company_id}/reconciliation/skattekonto/2026-12-31/{uuid4()}_x.pdf",
            "sha256": "nothex",
            "note": None,
            "uploaded_by": str(s.user_id),
          },
        )
      # The savepoint kept the request's transaction usable.
      assert await store.list_attachment_rows(session, s.company_id, "skattekonto", "2026-12-31") == []
