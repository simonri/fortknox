"""The complete archive's download link (Fortknox-only: Accounted's browser downloads carry the session cookie)."""

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from api.bookkeeping import documents_bucket
from api.common.route_context import request_user
from api.models.user import User
from api.reports import archive_download, full_archive_export
from api.settings import Environment, settings
from api.tests.reports.conftest import Books
from api.tests.tenancy.test_company_routes import retained_source
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

LINK = "/reports/archive-download"
ARCHIVE = "/reports/full-archive"
NO_STORE = "private, no-store"


async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
  for part in parts:
    yield part


@pytest.fixture
def stream(monkeypatch: pytest.MonkeyPatch) -> Mock:
  mock = Mock(side_effect=lambda *_a, **_k: chunks(b"PK", b"-zip"))
  monkeypatch.setattr(full_archive_export, "stream_full_archive", mock)
  return mock


async def link(client: httpx.AsyncClient, url: str = f"{ARCHIVE}?scope=all") -> str:
  res = await client.post(LINK, json={"url": url})
  assert res.status_code == 200, res.text
  assert res.headers["cache-control"] == NO_STORE
  made: str = res.json()["data"]["url"]
  return made


class TestCreateLink:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.post(LINK, json={"url": ARCHIVE})).status_code == 401

  @pytest.mark.parametrize(
    "body",
    [
      {},
      {"url": "/reports/bokslutsbilagor?period_id=x"},
      {"url": "https://evil.example/reports/full-archive"},
      {"url": "//evil.example/reports/full-archive"},
      {"url": "/reports/full-archive/../kpi"},
    ],
  )
  async def test_answers_400_for_anything_but_an_archive_url(self, client: httpx.AsyncClient, books: Books, body: dict[str, Any]) -> None:
    assert (await client.post(LINK, json=body)).status_code == 400

  async def test_signs_nothing_without_a_signing_secret_in_production(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "STORAGE_SIGNING_SECRET", "")
    monkeypatch.setattr(settings, "ENV", Environment.production)
    res = await client.post(LINK, json={"url": ARCHIVE})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "INTERNAL_ERROR")


class TestDownload:
  async def test_streams_the_archive_the_link_names_without_a_bearer(self, client: httpx.AsyncClient, books: Books, stream: Mock) -> None:
    url = await link(client, f"{ARCHIVE}?scope=period&period_id={books.period_id}&include_documents=false")
    res = await _anonymous_get(client, url)
    assert res.status_code == 200
    assert res.content == b"PK-zip"
    assert res.headers["content-disposition"].startswith(f'attachment; filename="arkiv_{books.period_id}.zip"')
    assert res.headers["cache-control"] == NO_STORE
    [call] = stream.call_args_list
    assert call.args == (books.company_id,)
    assert call.kwargs == {"scope": "period", "period_id": str(books.period_id), "include_documents": False}

  async def test_reads_the_role_when_the_download_starts(self, client: httpx.AsyncClient, books: Books, stream: Mock) -> None:
    url = await link(client)
    await books.role("member")
    res = await _anonymous_get(client, url)
    assert (res.status_code, res.json()["error"]["code"]) == (403, "FORBIDDEN")
    stream.assert_not_called()

  async def test_keeps_the_company_the_link_was_made_for(self, client: httpx.AsyncClient, books: Books, stream: Mock) -> None:
    url = await link(client)
    other = (url.replace(str(books.company_id), str(uuid4())), url.replace("scope%3Dall", "scope%3Dperiod%26period_id%3Dx"))
    for changed in other:
      assert changed != url
      assert (await _anonymous_get(client, changed)).status_code == 401
    stream.assert_not_called()

  async def test_refuses_a_missing_token_and_an_expired_link(
    self, client: httpx.AsyncClient, books: Books, stream: Mock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    assert (await _anonymous_get(client, LINK)).status_code == 401
    monkeypatch.setattr(archive_download, "LINK_TTL_SECONDS", -1)
    assert (await _anonymous_get(client, await link(client))).status_code == 401
    stream.assert_not_called()

  async def test_refuses_a_storage_token(self, client: httpx.AsyncClient, books: Books, stream: Mock) -> None:
    target = f"{books.user_id}/{books.company_id}{ARCHIVE}"
    token = documents_bucket.sign_object_token("download", target, 4_000_000_000)
    assert (await client.get(LINK, params={"target": target, "token": token})).status_code == 401
    stream.assert_not_called()

  async def test_streams_the_retained_migration_source_to_its_owner(self, client: httpx.AsyncClient, books: Books, user: User, stream: Mock) -> None:
    source = await retained_source(books.session, user, books.company_id)
    url = await link(client, f"/company/{books.company_id}/migration-reset/archive?include_documents=false")
    res = await _anonymous_get(client, url)
    assert (res.status_code, res.content) == (200, b"PK-zip")
    assert "migration_reset_archive_" in res.headers["content-disposition"]
    assert stream.call_args_list[0].args == (source,)
    assert stream.call_args_list[0].kwargs == {"scope": "all", "include_documents": False}

  async def test_a_removed_member_gets_nothing(self, client: httpx.AsyncClient, books: Books, stream: Mock) -> None:
    url = await link(client)
    await books.session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": books.company_id})
    assert (await _anonymous_get(client, url)).status_code == 403
    stream.assert_not_called()


async def _anonymous_get(client: httpx.AsyncClient, url: str) -> httpx.Response:
  """The browser's download: the same app, with no signed-in user."""
  app: Any = client._transport.app  # type: ignore[attr-defined]
  override = app.dependency_overrides.pop(request_user, None)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.get(url)
  finally:
    if override is not None:
      app.dependency_overrides[request_user] = override
