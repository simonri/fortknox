"""Port of src/app/api/reconciliation/accounts/__tests__/attachments-route.test.ts (6 cases): GET/POST
/reconciliation/accounts/{accountKey}/attachments and GET/DELETE .../attachments/{attachmentId}. The policy layer is
replaced as the TS mocked it; the wrapper (auth, company, write guard) is real.
"""

from typing import Any
from uuid import uuid4

import httpx
import pytest
from api.reconciliation import attachments, attachments_store
from api.reconciliation.attachments import ReconciliationAttachmentError
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder, anonymous, make_viewer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ATTACHMENT_ID = "11111111-1111-4111-8111-111111111111"
ATTACHMENT = {
  "id": ATTACHMENT_ID,
  "account_key": "manual:2350",
  "through_date": "2026-12-31",
  "file_name": "kontoutdrag.pdf",
  "mime_type": "application/pdf",
  "size_bytes": 10,
  "sha256": "ab" * 32,
  "note": None,
  "uploaded_by": "user-1",
  "uploaded_at": "2027-01-10T08:00:00Z",
  "removed_at": None,
  "removed_by": None,
  "removed_reason": None,
}


class Mocks:
  def __init__(self) -> None:
    self.list = Recorder([ATTACHMENT])
    self.attach = Recorder(ATTACHMENT)
    self.remove = Recorder({**ATTACHMENT, "removed_at": "2027-01-11T08:00:00Z", "removed_by": "user-1"})
    self.download = Recorder((b"%PDF", None))
    self.get_row = Recorder(None)


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()

  async def list_(*args: Any, **kwargs: Any) -> Any:
    return await m.list(*args, **kwargs)

  async def attach(*args: Any, **kwargs: Any) -> Any:
    return await m.attach(*args, **kwargs)

  async def remove(*args: Any, **kwargs: Any) -> Any:
    return await m.remove(*args, **kwargs)

  async def download(*args: Any, **kwargs: Any) -> Any:
    return await m.download(*args, **kwargs)

  async def get_row(*args: Any, **kwargs: Any) -> Any:
    return await m.get_row(*args, **kwargs)

  monkeypatch.setattr(attachments, "list_attachments", list_)
  monkeypatch.setattr(attachments, "attach_underlag", attach)
  monkeypatch.setattr(attachments, "remove_underlag", remove)
  monkeypatch.setattr(attachments, "download_underlag", download)
  monkeypatch.setattr(attachments_store, "get_attachment_row", get_row)
  return m


class TestDashboardUnderlagRoutes:
  async def test_401_without_a_session(self, app: FastAPI, tenant: Seeded, mocks: Mocks) -> None:
    res = await anonymous(app, "GET", "/reconciliation/accounts/manual:2350/attachments?through_date=2026-12-31")
    assert res.status_code == 401

  async def test_get_lists_the_files_for_the_date_400s_without_a_date_404s_a_bad_key(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    ok = await client.get("/reconciliation/accounts/manual:2350/attachments?through_date=2026-12-31&include_removed=1")
    assert ok.status_code == 200
    assert len(ok.json()["data"]["attachments"]) == 1
    args, kwargs = mocks.list.calls[0]
    assert args[1:] == (tenant.company_id, "manual:2350", "2026-12-31")
    assert kwargs == {"include_removed": True}

    no_date = await client.get("/reconciliation/accounts/manual:2350/attachments")
    assert no_date.status_code == 400
    bad_key = await client.get("/reconciliation/accounts/2350/attachments?through_date=2026-12-31")
    assert bad_key.status_code == 404

  async def test_post_attaches_the_multipart_file_with_its_date_and_note_and_maps_policy_refusals_to_400_and_code(
    self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks
  ) -> None:
    res = await client.post(
      "/reconciliation/accounts/manual:2350/attachments",
      files={"file": ("kontoutdrag.pdf", bytes([0x25, 0x50, 0x44, 0x46]), "application/pdf")},
      data={"through_date": "2026-12-31", "note": "Kontoutdrag december"},
    )
    assert res.status_code == 201
    args, _ = mocks.attach.calls[0]
    assert args[1:4] == (tenant.company_id, tenant.user_id, "manual:2350")
    given = args[4]
    assert given["through_date"] == "2026-12-31"
    assert given["note"] == "Kontoutdrag december"
    assert (given["file"]["name"], given["file"]["type"], given["file"]["size"]) == ("kontoutdrag.pdf", "application/pdf", 4)

    mocks.attach.result = ReconciliationAttachmentError("Filtypen stöds inte.", "INVALID_FILE")
    refused = await client.post(
      "/reconciliation/accounts/manual:2350/attachments",
      files={"file": ("x.csv", b"x", "text/csv")},
      data={"through_date": "2026-12-31"},
    )
    assert refused.status_code == 400
    assert refused.json()["code"] == "INVALID_FILE"

  async def test_post_400s_without_a_file_or_a_date_and_requires_write_permission(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    no_file = await client.post("/reconciliation/accounts/manual:2350/attachments", files={"through_date": (None, "2026-12-31")})
    assert no_file.status_code == 400
    no_date = await client.post("/reconciliation/accounts/manual:2350/attachments", files={"file": ("x.pdf", b"x", "application/pdf")})
    assert no_date.status_code == 400

    await make_viewer(session, tenant)
    forbidden = await client.post(
      "/reconciliation/accounts/manual:2350/attachments",
      files={"file": ("x.pdf", b"x", "application/pdf")},
      data={"through_date": "2026-12-31"},
    )
    assert forbidden.status_code == 403
    assert mocks.attach.calls == []

  async def test_get_file_streams_the_bytes_inline_after_the_row_authorizes_404s_otherwise(
    self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks
  ) -> None:
    mocks.get_row.result = {**ATTACHMENT, "storage_bucket": "documents", "storage_path": f"documents/{tenant.company_id}/reconciliation/x"}
    res = await client.get(f"/reconciliation/accounts/manual:2350/attachments/{ATTACHMENT_ID}")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/pdf"
    assert res.headers["content-disposition"].startswith("inline")
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.content == b"%PDF"

    # A row whose key is not in the company's folder of the documents bucket is not found, and nothing is read.
    mocks.download.calls.clear()
    for bucket, path in (("documents", f"documents/{uuid4()}/reconciliation/x"), ("sie-files", f"documents/{tenant.company_id}/reconciliation/x")):
      mocks.get_row.result = {**ATTACHMENT, "storage_bucket": bucket, "storage_path": path}
      elsewhere = await client.get(f"/reconciliation/accounts/manual:2350/attachments/{ATTACHMENT_ID}")
      assert elsewhere.status_code == 404
    assert mocks.download.calls == []

    mocks.get_row.result = None
    missing = await client.get(f"/reconciliation/accounts/manual:2350/attachments/{ATTACHMENT_ID}")
    assert missing.status_code == 404
    bad_id = await client.get("/reconciliation/accounts/manual:2350/attachments/nope")
    assert bad_id.status_code == 404

  async def test_delete_stamps_removal_with_an_optional_reason_409s_an_already_removed_file_404s_unknown(
    self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks
  ) -> None:
    url = f"/reconciliation/accounts/manual:2350/attachments/{ATTACHMENT_ID}"
    res = await client.request("DELETE", url, json={"reason": "fel fil"})
    assert res.status_code == 200
    args, kwargs = mocks.remove.calls[-1]
    assert args[1:] == (tenant.company_id, tenant.user_id, "manual:2350", ATTACHMENT_ID)
    assert kwargs == {"reason": "fel fil"}

    empty = await client.request("DELETE", url)
    assert empty.status_code == 200
    assert mocks.remove.calls[-1][1] == {"reason": None}

    mocks.remove.result = ReconciliationAttachmentError("Underlaget är redan borttaget.", "ALREADY_REMOVED")
    gone = await client.request("DELETE", url)
    assert gone.status_code == 409

    mocks.remove.result = None
    unknown = await client.request("DELETE", url)
    assert unknown.status_code == 404
