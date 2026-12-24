"""Port of src/lib/invoices/__tests__/rot-rut-archive-file.test.ts (3): archive_rot_rut_payout_file, the one archive step
behind the web route (best-effort) and the MCP tool (the only way its file leaves the server). The TS mocked
uploadDocument; here the document service archives for real and the cases read the rows and the stored file back."""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import document_service
from api.invoices.rot_rut_service import archive_rot_rut_payout_file
from api.models.user import User
from api.tests.invoicing.conftest import refuse
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request, request_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FILE = {"xml": "<ns1:Begaran/>", "file_name": "rot_begaran_2026-10-22.xml"}


async def document(session: AsyncSession, document_id: str) -> Any:
  return (await session.execute(text("SELECT * FROM document_attachments WHERE id = CAST(:id AS uuid)"), {"id": document_id})).mappings().one()


class TestArchiveRotRutPayoutFile:
  async def test_stores_the_file_as_system_rakenskapsinformation_and_points_the_begaran_at_it(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_request(session, company, user)
    uploads: list[tuple[Any, ...]] = []
    real = document_service.upload_document

    async def recorded(session_: AsyncSession, *args: Any) -> Any:
      uploads.append(args)
      return await real(session_, *args)

    monkeypatch.setattr(document_service, "upload_document", recorded)
    archived = await archive_rot_rut_payout_file(session, user.id, company, REQUEST_ID, FILE)
    assert archived.linked is True
    assert uploads == [(user.id, company, {"name": FILE["file_name"], "buffer": FILE["xml"].encode()}, {"upload_source": "system"})]
    doc = await document(session, archived.document_id)
    assert (doc["company_id"], doc["file_name"], doc["storage_path"], doc["upload_source"]) == (
      company,
      FILE["file_name"],
      archived.storage_path,
      "system",
    )
    assert str((await request_row(session))["file_document_id"]) == archived.document_id

  async def test_reports_linked_false_when_the_pointer_update_fails_the_file_is_archived_either_way(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_request(session, company, user)
    async with refuse(session, "rot_rut_payout_requests", "UPDATE", "update failed"):
      archived = await archive_rot_rut_payout_file(session, user.id, company, REQUEST_ID, FILE)
    assert archived.linked is False
    assert (await document(session, archived.document_id))["file_name"] == FILE["file_name"]
    assert (await request_row(session))["file_document_id"] is None

  async def test_raises_when_the_file_cannot_be_stored_before_touching_the_begaran(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_request(session, company, user)

    async def unavailable(*_args: Any, **_kwargs: Any) -> Any:
      raise RuntimeError("storage unavailable")

    monkeypatch.setattr(document_service, "upload_document", unavailable)
    with pytest.raises(RuntimeError, match="storage unavailable"):
      await archive_rot_rut_payout_file(session, user.id, company, REQUEST_ID, FILE)
    assert (await request_row(session))["file_document_id"] is None
