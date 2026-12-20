"""Port of tests/pg/reconciliation-attachment-key-inside-company.pg.test.ts.

guard_reconciliation_attachment_storage_path (20261125162000, kept SQL): a member's reconciliation attachment names a
file in its own company's folder of the documents bucket, where attach_underlag puts it. Another bucket, another
company's folder, a key outside the company folder or a key that is not plain is refused with 42501. Server code is not
checked: Accounted's service role and superuser are a session with no acting user here.
"""

from uuid import UUID, uuid4

import pytest
from api.reconciliation.attachments import attachment_storage_path
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, refused, scalar, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SHA = "cd" * 32
REFUSAL = "storage_path must be a file in the company's own folder of the documents bucket"


async def insert_attachment(
  session: AsyncSession, company_id: UUID, uploaded_by: UUID, storage_path: str, storage_bucket: str = "documents", row_id: UUID | None = None
) -> None:
  await session.execute(
    text("""
      INSERT INTO account_reconciliation_attachments
        (id, company_id, account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256, uploaded_by)
      VALUES (:id, :c, 'manual:2350', '2026-12-31', 'kontoutdrag.pdf', 'application/pdf', 1234, :bucket, :path, :sha, :u)
    """),
    {"id": row_id or uuid4(), "c": company_id, "bucket": storage_bucket, "path": storage_path, "sha": SHA, "u": uploaded_by},
  )


async def member_attach(session: AsyncSession, user_id: UUID, company_id: UUID, storage_path: str) -> None:
  """The member inserts an attachment row with this key as themselves."""
  async with as_user(session, user_id, company_id):
    await insert_attachment(session, company_id, user_id, storage_path)


async def member_refused(session: AsyncSession, member: Seeded, storage_path: str, storage_bucket: str = "documents") -> None:
  async with as_user(session, member.user_id, member.company_id):
    async with refused(session, REFUSAL) as refusal:
      await insert_attachment(session, member.company_id, member.user_id, storage_path, storage_bucket)
  assert refusal.sqlstate == "42501", (storage_bucket, storage_path)


def own_key(company_id: UUID, file_name: str = "kontoutdrag.pdf") -> str:
  """Where attach_underlag puts a file of this company."""
  return attachment_storage_path(company_id, "manual:2350", "2026-12-31", file_name)


class TestGuardReconciliationAttachmentStoragePath:
  @pytest.mark.parametrize(
    "file_name",
    [
      "kontoutdrag.pdf",
      "Skattekontoutdrag från Byrån.pdf",
      "../../x.pdf",
      pytest.param(
        "%2e%2e?#.pdf", marks=behind_pin("files", "src/lib/reconciliation/attachments.ts", "the storage key goes through the archive's key sanitiser")
      ),
      ".pdf",
    ],
  )
  async def test_lets_a_member_attach_a_file_where_attach_underlag_puts_it_whatever_its_name(self, session: AsyncSession, file_name: str) -> None:
    a = await seed_company(session)
    await member_attach(session, a.user_id, a.company_id, own_key(a.company_id, file_name))

  async def test_refuses_a_key_in_another_company_folder(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await member_refused(session, a, own_key(b.company_id))

  async def test_refuses_any_bucket_but_documents(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    for bucket in ("receipts", "sie-files", "Documents", ""):
      await member_refused(session, a, own_key(a.company_id), bucket)

  async def test_refuses_a_key_outside_the_company_folder_a_legacy_uploader_key_included(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    for key in (
      f"{a.company_id}/reconciliation/kontoutdrag.pdf",
      f"reconciliation/documents/{a.company_id}/kontoutdrag.pdf",
      f"documents/{a.user_id}/1767000000000_kontoutdrag.pdf",
      f"documents/{a.company_id}",
      f"documents/{a.company_id}x/kontoutdrag.pdf",
      # The company id as the database writes it, in lower case: the folder a member's upload can reach.
      f"documents/{str(a.company_id).upper()}/reconciliation/kontoutdrag.pdf",
    ):
      await member_refused(session, a, key)

  async def test_judges_a_member_of_two_companies_by_the_row_company_not_the_membership(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await insert_company_member(session, b.company_id, a.user_id, "member")
    await member_refused(session, a, own_key(b.company_id))
    await member_attach(session, a.user_id, b.company_id, own_key(b.company_id))

  async def test_refuses_a_key_with_an_empty_dot_or_dotdot_part_or_a_character_a_url_reads_differently(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    own = f"documents/{a.company_id}"
    for key in (
      f"{own}/../{b.company_id}/reconciliation/kontoutdrag.pdf",
      f"{own}/./kontoutdrag.pdf",
      f"{own}//kontoutdrag.pdf",
      f"{own}/",
      f"{own}/reconciliation/",
      f"{own}/%2e%2e/{b.company_id}/kontoutdrag.pdf",
      f"{own}/..\\{b.company_id}/kontoutdrag.pdf",
      f"{own}/kontoutdrag.pdf?download=1",
      f"{own}/kontoutdrag.pdf#y",
      f"{own}/.\n./{b.company_id}/kontoutdrag.pdf",
    ):
      await member_refused(session, a, key)

  async def test_leaves_server_code_alone_a_session_with_no_acting_user_writes_any_bucket_and_key(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    row_id = uuid4()
    await insert_attachment(session, a.company_id, a.user_id, str(row_id), "pg-fixture", row_id)
    assert await scalar(session, "SELECT count(*) FROM account_reconciliation_attachments WHERE id = :id", id=row_id) == 1
