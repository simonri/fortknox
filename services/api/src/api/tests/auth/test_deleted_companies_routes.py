"""Ports of src/app/api/account/deleted-companies/__tests__/route.test.ts and
src/app/api/account/deleted-companies/[id]/archive/__tests__/route.test.ts, over the real app.

The TS mocked requireAuth, the service client and the two libraries. Here the caller is the app's test user, and
tenancy's deleted-company-export and reports' full-archive-export (PortStubs until tenancy.api.06 and reports.api.05)
are replaced by recorders, as the TS replaced them with mocks.
"""

import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.auth.identity import InMemoryIdentityProvider
from api.common.route_context import request_user
from api.companies import deleted_company_export
from api.companies.deleted_company_export import DeletedCompanyExport, DeletedCompanyExportAccess
from api.models.user import User
from api.reports import full_archive_export
from api.reports.full_archive_export import ArchiveSizeEstimate
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

COMPANY = "5f0c2a8e-3b1d-4c6e-9a7f-1e2d3c4b5a69"
OPEN_COMPANY: DeletedCompanyExport = {"id": COMPANY, "name": "Acme AB", "archivedAt": "2026-11-02T10:00:00Z", "exportUntil": "2028-05-02"}


@pytest_asyncio.fixture
async def anon(app: FastAPI) -> AsyncIterator[None]:
  previous = app.dependency_overrides[request_user]
  app.dependency_overrides[request_user] = lambda: None
  yield
  app.dependency_overrides[request_user] = previous


@pytest.fixture(autouse=True)
def _provider(idp: InMemoryIdentityProvider, hosted: pytest.MonkeyPatch) -> None:
  """A factor-less user: require_auth lets the AAL1 session through."""


class Recorder:
  def __init__(self) -> None:
    self.calls: dict[str, list[tuple[Any, ...]]] = {"list": [], "authorize": [], "estimate": [], "stream": []}
    self.companies: list[DeletedCompanyExport] | Exception = []
    self.access: DeletedCompanyExportAccess | Exception = DeletedCompanyExportAccess(ok=True, company=OPEN_COMPANY)
    self.chunks: list[bytes] = [b"PK"]


@pytest.fixture
def libs(monkeypatch: pytest.MonkeyPatch) -> Recorder:
  rec = Recorder()

  async def list_exports(session: Any, user_id: UUID) -> list[DeletedCompanyExport]:
    rec.calls["list"].append((user_id,))
    if isinstance(rec.companies, Exception):
      raise rec.companies
    return rec.companies

  async def authorize(session: Any, user_id: UUID, company_id: UUID) -> DeletedCompanyExportAccess:
    rec.calls["authorize"].append((user_id, company_id))
    if isinstance(rec.access, Exception):
      raise rec.access
    return rec.access

  async def estimate(session: Any, company_id: UUID, scope: str, period_id: UUID | None = None) -> ArchiveSizeEstimate:
    rec.calls["estimate"].append((company_id, scope))
    return ArchiveSizeEstimate(total_bytes=1234, document_bytes=1000, document_count=3)

  def stream(company_id: UUID, **options: Any) -> AsyncIterator[bytes]:
    rec.calls["stream"].append((company_id, options))

    async def chunks() -> AsyncIterator[bytes]:
      for chunk in rec.chunks:
        yield chunk

    return chunks()

  monkeypatch.setattr(deleted_company_export, "list_deleted_company_exports", list_exports)
  monkeypatch.setattr(deleted_company_export, "authorize_deleted_company_export", authorize)
  monkeypatch.setattr(full_archive_export, "estimate_archive_size", estimate)
  monkeypatch.setattr(full_archive_export, "stream_full_archive", stream)
  return rec


class TestListDeletedCompanies:
  async def test_returns_401_when_not_authenticated(self, client: httpx.AsyncClient, anon: None, libs: Recorder) -> None:
    assert (await client.get("/account/deleted-companies")).status_code == 401
    assert libs.calls["list"] == []

  async def test_lists_the_signed_in_persons_deleted_companies(self, client: httpx.AsyncClient, user: User, libs: Recorder) -> None:
    libs.companies = [{"id": "c-1", "name": "Acme AB", "archivedAt": "2026-11-02T10:00:00Z", "exportUntil": "2028-05-02"}]
    res = await client.get("/account/deleted-companies")
    assert res.status_code == 200
    assert res.json()["data"] == libs.companies
    assert libs.calls["list"] == [(user.id,)]
    assert res.headers["cache-control"] == "private, no-store"

  async def test_returns_500_when_the_list_cannot_be_read(self, client: httpx.AsyncClient, libs: Recorder) -> None:
    libs.companies = RuntimeError("database unavailable")
    assert (await client.get("/account/deleted-companies")).status_code == 500


def archive_url(company_id: str = COMPANY, query: str = "") -> str:
  return f"/account/deleted-companies/{company_id}/archive{query}"


class TestDeletedCompanyArchive:
  async def test_returns_401_when_not_authenticated(self, client: httpx.AsyncClient, anon: None, libs: Recorder) -> None:
    assert (await client.get(archive_url())).status_code == 401
    assert libs.calls["authorize"] == []

  async def test_returns_404_for_an_id_that_is_not_a_uuid_without_a_lookup(self, client: httpx.AsyncClient, libs: Recorder) -> None:
    res = await client.get(archive_url("not-a-uuid"))
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"
    assert libs.calls["authorize"] == []

  async def test_returns_404_for_a_uuid_with_a_trailing_newline_without_a_lookup(self, client: httpx.AsyncClient, libs: Recorder) -> None:
    res = await client.get(archive_url(f"{COMPANY}%0A"))
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"
    assert libs.calls["authorize"] == []

  async def test_returns_404_when_the_person_may_not_export_this_company(self, client: httpx.AsyncClient, libs: Recorder) -> None:
    libs.access = DeletedCompanyExportAccess(ok=False, reason="not_found")
    res = await client.get(archive_url())
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"
    assert libs.calls["stream"] == []

  async def test_returns_410_once_the_18_month_window_has_closed(self, client: httpx.AsyncClient, libs: Recorder) -> None:
    libs.access = DeletedCompanyExportAccess(ok=False, reason="window_closed", export_until="2028-05-02")
    res = await client.get(archive_url())
    assert res.status_code == 410
    assert res.json()["error"]["code"] == "DELETED_COMPANY_EXPORT_CLOSED"
    assert libs.calls["stream"] == []

  async def test_returns_500_when_the_access_check_fails(self, client: httpx.AsyncClient, libs: Recorder) -> None:
    libs.access = RuntimeError("database unavailable")
    assert (await client.get(archive_url())).status_code == 500
    assert libs.calls["stream"] == []

  async def test_checks_access_for_the_signed_in_user_and_the_path_id(self, client: httpx.AsyncClient, user: User, libs: Recorder) -> None:
    await client.get(archive_url())
    assert libs.calls["authorize"] == [(user.id, UUID(COMPANY))]

  async def test_answers_the_size_estimate_with_estimate_1(self, client: httpx.AsyncClient, libs: Recorder) -> None:
    res = await client.get(archive_url(query="?estimate=1"))
    assert res.status_code == 200
    assert res.json()["data"] == {"total_bytes": 1234, "document_bytes": 1000, "document_count": 3}
    assert libs.calls["estimate"] == [(UUID(COMPANY), "all")]
    assert libs.calls["stream"] == []

  async def test_streams_the_full_archive_of_the_deleted_company_with_documents(self, client: httpx.AsyncClient, libs: Recorder) -> None:
    libs.chunks = [b"PK", b"-zip-"]
    res = await client.get(archive_url())
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/zip"
    assert res.headers["cache-control"] == "private, no-store"
    assert re.search(rf"arkiv_raderat_{COMPANY}_\d{{8}}\.zip", res.headers["content-disposition"])
    assert res.content == b"PK-zip-"
    assert libs.calls["stream"] == [(UUID(COMPANY), {"scope": "all", "include_documents": True})]
