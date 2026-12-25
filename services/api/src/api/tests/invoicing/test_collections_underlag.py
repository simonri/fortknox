"""Port of src/lib/collections/__tests__/underlag.test.ts, over real vouchers and the in-memory documents bucket."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import document_service
from api.invoices.collections_rows import Row, read_row
from api.invoices.collections_underlag import copy_document_to_voucher, link_document_once
from api.models.user import User
from api.tests.bookkeeping.documents_fakes import FakeBucket, bucket_fixture, documents_owner_fixture  # noqa: F401 (fixtures)
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry
from sqlalchemy.ext.asyncio import AsyncSession

BYTES = b"%PDF-1.4 settlement"
SYSTEM = {"upload_source": "system", "extractionOwner": "none"}


@dataclass
class World:
  session: AsyncSession
  user: str
  company: str
  d_voucher: str
  c_voucher: str
  # On the D voucher.
  linked: str
  free: str

  async def row(self, document_id: str) -> Row:
    row = await read_row(self.session, "SELECT * FROM document_attachments WHERE id = CAST(:i AS uuid)", i=document_id)
    assert row is not None
    return row

  async def copy(self, company: str | None = None) -> str:
    return await copy_document_to_voucher(
      self.session,
      company_id=company or self.company,
      user_id=self.user,
      document_id=self.linked,
      journal_entry_id=self.c_voucher,
      scope="collection-settlement:s-1",
    )


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User, company: UUID, bucket: FakeBucket, documents_owner: Any) -> World:
  seeded = Seeded(user.id, company, await insert_fiscal_period(session, user.id, company))
  d_voucher, c_voucher = [str(await insert_posted_journal_entry(session, seeded, voucher_number=n)) for n in (1, 2)]

  async def upload(name: str, data: bytes) -> str:
    document = await document_service.upload_document(session, str(user.id), str(company), {"name": name, "buffer": data, "type": "application/pdf"}, SYSTEM)
    return str(document["id"])

  linked = await upload("Avrakning.pdf", BYTES)
  free = await upload("Annan.pdf", b"%PDF-1.4 other")
  world = World(session, str(user.id), str(company), d_voucher, c_voucher, linked, free)
  assert await link_document_once(session, company, linked, d_voucher)
  return world


@pytest.mark.asyncio
class TestLinkDocumentOnce:
  async def test_links_a_free_document_leaves_one_already_on_the_voucher_and_never_moves_one_from_another(self, world: World) -> None:
    s, company = world.session, world.company
    assert await link_document_once(s, company, world.free, world.c_voucher) is True
    free = await world.row(world.free)
    assert (free["journal_entry_id"], free["link_basis"]) == (world.c_voucher, "system_derived")
    assert await link_document_once(s, company, world.linked, world.d_voucher) is True
    assert await link_document_once(s, company, world.linked, world.c_voucher) is False
    assert await link_document_once(s, company, None, world.c_voucher) is False
    assert (await world.row(world.linked))["journal_entry_id"] == world.d_voucher


@pytest.mark.asyncio
class TestCopyDocumentToVoucher:
  async def test_archives_the_same_bytes_on_the_other_voucher_under_a_deterministic_key(self, world: World, bucket: FakeBucket) -> None:
    copy_id = await world.copy()
    assert copy_id != world.linked
    copy = await world.row(copy_id)
    expected = {
      "company_id": world.company,
      "user_id": world.user,
      "file_name": "Avrakning.pdf",
      "mime_type": "application/pdf",
      "upload_source": "system",
      "journal_entry_id": world.c_voucher,
      "link_basis": "system_derived",
    }
    assert {key: copy[key] for key in expected} == expected
    assert bucket.objects[copy["storage_path"]].data == BYTES
    # A run that died after the copy finds it again.
    assert await world.copy() == copy_id

  async def test_refuses_bytes_that_do_not_match_the_recorded_hash(self, world: World, bucket: FakeBucket) -> None:
    path = (await world.row(world.linked))["storage_path"]
    bucket.objects[path] = type(bucket.objects[path])(b"tampered", "application/pdf")
    uploads = len(bucket.calls["upload"])
    with pytest.raises(RuntimeError, match="does not match its recorded hash"):
      await world.copy()
    assert len(bucket.calls["upload"]) == uploads

  async def test_refuses_a_document_of_another_company(self, world: World) -> None:
    with pytest.raises(RuntimeError, match="not found"):
      await world.copy(company="00000000-0000-4000-8000-000000000002")
