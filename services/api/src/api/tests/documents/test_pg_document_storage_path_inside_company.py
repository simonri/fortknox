"""Port of tests/pg/document-storage-path-inside-company.pg.test.ts.

guard_document_storage_path (20261123092000, kept SQL): a member's document row keeps storage_path inside its own
company. The company folder is allowed, and so is a key another row of the same company already holds (a copy of a stored
file, a legacy uploader key); any other key is refused with 42501. Server code is not checked: Accounted's service role
is a session with no acting user here.
"""

from uuid import UUID, uuid4

import pytest
from api.documents.service import create_document_version
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, refused, scalar, seed_company, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REFUSAL = "storage_path must be a file of the document's own company"


def sha() -> str:
  return uuid4().hex.ljust(64, "0")


async def seed_document(session: AsyncSession, owner: Seeded, storage_path: str) -> UUID:
  """A document row written with no acting user, as fixtures (and server code) are."""
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash)
      VALUES (:id, :u, :c, :path, 'kvitto.pdf', 1024, 'application/pdf', :sha)
    """),
    {"id": document_id, "u": owner.user_id, "c": owner.company_id, "path": storage_path, "sha": sha()},
  )
  return document_id


async def member_insert(session: AsyncSession, member: Seeded, storage_path: str) -> None:
  """The member inserts a document row with this key as themselves."""
  async with as_user(session, member.user_id, member.company_id):
    await seed_document(session, member, storage_path)


async def member_insert_refused(session: AsyncSession, member: Seeded, storage_path: str) -> None:
  async with as_user(session, member.user_id, member.company_id):
    async with refused(session, REFUSAL) as refusal:
      await seed_document(session, member, storage_path)
  assert refusal.sqlstate == "42501", storage_path


async def key_of(session: AsyncSession, document_id: UUID) -> str:
  return str(await scalar(session, "SELECT storage_path FROM document_attachments WHERE id = :id", id=document_id))


class TestGuardDocumentStoragePath:
  async def test_lets_a_member_write_a_key_in_the_company_folder(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    await member_insert(session, a, f"documents/{a.company_id}/{a.user_id}/1767000000000_kvitto.pdf")

  async def test_refuses_a_key_in_another_company_folder(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    key_of_b = f"documents/{b.company_id}/{b.user_id}/1767000000000_faktura.pdf"
    await seed_document(session, b, key_of_b)
    await member_insert_refused(session, a, key_of_b)

  async def test_refuses_a_legacy_uploader_key_that_no_row_of_the_company_holds(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    legacy_of_b = f"documents/{b.user_id}/1767000000000_faktura.pdf"
    await seed_document(session, b, legacy_of_b)
    await member_insert_refused(session, a, legacy_of_b)
    # The member's own legacy folder is no exception: the key names no company.
    await member_insert_refused(session, a, f"documents/{a.user_id}/1767000000000_kvitto.pdf")

  async def test_lets_a_member_write_a_key_another_row_of_the_same_company_holds(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    legacy_of_a = f"documents/{a.user_id}/1767000000000_kvitto.pdf"
    await seed_document(session, a, legacy_of_a)
    await member_insert(session, a, legacy_of_a)

  async def test_judges_a_member_of_two_companies_by_the_row_company_not_the_membership(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await insert_company_member(session, b.company_id, a.user_id, "member")
    await set_active_company(session, a.user_id, a.company_id)
    legacy_of_b = f"documents/{b.user_id}/1767000000000_faktura.pdf"
    await seed_document(session, b, legacy_of_b)
    await member_insert_refused(session, a, legacy_of_b)

  async def test_refuses_a_key_with_an_empty_dot_or_dotdot_part_or_a_character_a_url_reads_differently(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    own = f"documents/{a.company_id}"
    for key in (
      f"{own}/../{b.company_id}/1767000000000_faktura.pdf",
      f"{own}/./1767000000000_kvitto.pdf",
      f"{own}//1767000000000_kvitto.pdf",
      f"{own}/",
      f"{own}/%2e%2e/{b.company_id}/1767000000000_faktura.pdf",
      f"{own}/..\\{b.company_id}/1767000000000_faktura.pdf",
      f"{own}/x.pdf?download=1",
      f"{own}/x.pdf#y",
      f"{own}/.\n./{b.company_id}/1767000000000_faktura.pdf",
    ):
      await member_insert_refused(session, a, key)

  async def test_refuses_moving_an_own_row_onto_another_company_key_and_leaves_other_updates_alone(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    key_of_b = f"documents/{b.company_id}/{b.user_id}/1767000000000_faktura.pdf"
    await seed_document(session, b, key_of_b)
    # An older row on a legacy key nothing else holds: its other columns stay writable.
    legacy_row = await seed_document(session, a, f"documents/{a.user_id}/1767000000000_kvitto.pdf")

    async with as_user(session, a.user_id, a.company_id):
      async with refused(session, REFUSAL) as refusal:
        await session.execute(text("UPDATE document_attachments SET storage_path = :p WHERE id = :id"), {"p": key_of_b, "id": legacy_row})
      assert refusal.sqlstate == "42501"

      renamed = await session.execute(text("UPDATE document_attachments SET file_name = 'kvitto-mars.pdf' WHERE id = :id"), {"id": legacy_row})
      assert renamed.rowcount == 1  # type: ignore[attr-defined]

      # Naming the unchanged key in the update is no change either.
      restated = await session.execute(
        text("UPDATE document_attachments SET storage_path = storage_path, file_name = 'kvitto-april.pdf' WHERE id = :id"), {"id": legacy_row}
      )
      assert restated.rowcount == 1  # type: ignore[attr-defined]

  async def test_keeps_a_new_version_in_the_company_folder_create_document_version(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    original = await seed_document(session, a, f"documents/{a.company_id}/{a.user_id}/1767000000000_kvitto.pdf")

    async def version(key: str) -> UUID:
      return await create_document_version(session, a.user_id, original, key, "kvitto-v2.pdf", 11, "application/pdf", sha())

    async with as_user(session, a.user_id, a.company_id):
      async with refused(session, REFUSAL) as refusal:
        await version(f"documents/{a.user_id}/1767000000001_kvitto-v2.pdf")
      assert refusal.sqlstate == "42501"
      key = f"documents/{a.company_id}/{a.user_id}/1767000000001_kvitto-v2.pdf"
      assert await key_of(session, await version(key)) == key

  async def test_leaves_server_code_alone_a_session_with_no_acting_user_writes_any_key(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await seed_document(session, b, f"documents/{b.company_id}/{b.user_id}/1767000000000_faktura.pdf")
    for key in (f"documents/{a.user_id}/1767000000000_kvitto.pdf", f"test/{uuid4()}.pdf"):
      assert await key_of(session, await seed_document(session, a, key)) == key
