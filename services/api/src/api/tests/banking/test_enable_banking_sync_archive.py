"""Not in the TS suite (sync.test.ts mocked uploadDocument): a raw PSD2 page from syncAccountTransactions goes through
the real document_service upload (content checks, storage, the document_attachments row) as räkenskapsinformation
(BFL 7 kap). The bank fetch and the route resolver are replaced as in test_enable_banking_sync_lib; storage is the
documents suites' FakeBucket."""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.open_banking.sync import sync_account_transactions
from api.tests.banking.test_enable_banking_sync_lib import CONNECTION_ID, Mocks, make_account
from api.tests.bookkeeping.documents_fakes import FakeBucket, bucket_fixture  # noqa: F401 (fixture)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


class RealUpload(Mocks):
  """The sync's seams without the uploadDocument replacement."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.bookkeeping import document_service

    real = document_service.upload_document
    super().__init__(monkeypatch)
    monkeypatch.setattr(document_service, "upload_document", real)


async def test_a_raw_page_is_archived_as_a_json_document(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, company: UUID, user: User, bucket: FakeBucket
) -> None:
  m = RealUpload(monkeypatch)
  m.fetch_default = {"transactions": [], "rawPages": ['{"transactions":[]}']}
  with capture_logs() as logs:
    await sync_account_transactions(session, str(company), str(user.id), CONNECTION_ID, make_account(), "2024-01-01", "2024-12-31", m.ingest)
  failures: list[Any] = [e for e in logs if "Failed to archive raw response" in e["event"]]
  assert failures == []
  row = (
    await session.execute(
      text("SELECT file_name, mime_type, upload_source FROM document_attachments WHERE company_id = :c ORDER BY created_at DESC LIMIT 1"),
      {"c": company},
    )
  ).one()
  assert row.file_name.startswith("psd2-response_conn-1_acc-uid-1_")
  assert row.file_name.endswith("_p1.json")
  assert (row.mime_type, row.upload_source) == ("application/json", "api")
