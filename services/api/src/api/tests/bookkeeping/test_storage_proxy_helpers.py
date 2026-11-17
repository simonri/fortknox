"""Port of src/lib/core/documents/__tests__/storage-proxy.test.ts (14 cases) against api.bookkeeping.storage_proxy.

Accounted's two origins were NEXT_PUBLIC_SUPABASE_URL (the storage host the signed URLs live on) and NEXT_PUBLIC_APP_URL
(the app serving /api/storage). In Fortknox both are the API (FORTKNOX_API_BASE_URL): the signed URLs are the API's
own and so is the /storage proxy. The tests set API_BASE_URL to the storage origin and pass the app URL explicitly
where Accounted's differed, so the rewrite is still seen moving a URL between two origins.
"""

from collections.abc import AsyncIterator

import pytest
from api.bookkeeping.storage_proxy import StorageProxyResolution, read_body_with_cap, resolve_upstream_storage_url, to_same_origin_storage_url
from api.settings import settings

STORAGE = "https://pwxtzglxptnnvjrpixpg.supabase.co"
APP = "https://app.accounted.se"
UPLOAD_URL = f"{STORAGE}/storage/v1/object/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf?token=eyJ.sig"
DOWNLOAD_URL = f"{STORAGE}/storage/v1/object/sign/documents/co-1/user-1/kvitto.pdf?token=eyJ.sig&download="


@pytest.fixture(autouse=True)
def storage_origin(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "API_BASE_URL", STORAGE)


def q(query: str) -> list[tuple[str, str]]:
  """new URLSearchParams(query), as the route hands it over (decoded pairs, blanks kept)."""
  from urllib.parse import parse_qsl

  return parse_qsl(query, keep_blank_values=True)


class TestToSameOriginStorageUrl:
  def test_moves_a_signed_upload_url_onto_the_app_origin_keeping_path_encoding_and_the_token(self) -> None:
    assert to_same_origin_storage_url(UPLOAD_URL, APP) == f"{APP}/storage/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf?token=eyJ.sig"

  def test_moves_a_signed_download_url_onto_the_app_origin_with_every_query_parameter(self) -> None:
    assert to_same_origin_storage_url(DOWNLOAD_URL, APP) == f"{APP}/storage/sign/documents/co-1/user-1/kvitto.pdf?token=eyJ.sig&download="

  def test_tolerates_a_trailing_slash_on_the_app_url(self) -> None:
    assert to_same_origin_storage_url(DOWNLOAD_URL, f"{APP}/").startswith(f"{APP}/storage/sign/")

  def test_leaves_the_url_alone_when_the_app_has_no_public_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert to_same_origin_storage_url(UPLOAD_URL, "") == UPLOAD_URL
    monkeypatch.setattr(settings, "API_BASE_URL", "")
    assert to_same_origin_storage_url(UPLOAD_URL) == UPLOAD_URL

  def test_leaves_urls_on_other_hosts_other_buckets_unsigned_paths_and_token_less_links_alone(self) -> None:
    assert to_same_origin_storage_url("https://storage.example/upload?token=signed", APP) == "https://storage.example/upload?token=signed"
    other_bucket = f"{STORAGE}/storage/v1/object/sign/avatars/a.png?token=t"
    assert to_same_origin_storage_url(other_bucket, APP) == other_bucket
    public_object = f"{STORAGE}/storage/v1/object/public/documents/a.pdf"
    assert to_same_origin_storage_url(public_object, APP) == public_object
    no_token = f"{STORAGE}/storage/v1/object/sign/documents/a.pdf"
    assert to_same_origin_storage_url(no_token, APP) == no_token
    assert to_same_origin_storage_url("not a url", APP) == "not a url"


class TestResolveUpstreamStorageUrl:
  def test_rebuilds_the_upstream_signed_url_for_upload_and_download_paths(self) -> None:
    assert resolve_upstream_storage_url("upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf", q("token=eyJ.sig")) == StorageProxyResolution(
      ok=True, url=f"{STORAGE}/storage/v1/object/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf?token=eyJ.sig"
    )
    assert resolve_upstream_storage_url("sign/documents/co-1/user-1/kvitto.pdf", q("token=eyJ.sig&download=")) == StorageProxyResolution(
      ok=True, url=f"{STORAGE}/storage/v1/object/sign/documents/co-1/user-1/kvitto.pdf?token=eyJ.sig&download="
    )

  def test_fails_closed_on_anything_that_is_not_a_signed_documents_bucket_object_path(self) -> None:
    unsupported = StorageProxyResolution(ok=False, reason="unsupported_path")
    for path in ("public/documents/a.pdf", "sign/avatars/a.png", "sign/documents/", "sign/documents/../bucket/x", "list/documents"):
      assert resolve_upstream_storage_url(path, q("token=t")) == unsupported, path

  def test_rejects_dot_segments_in_every_spelling_the_url_parser_would_normalise_away(self) -> None:
    for evil in (
      "sign/documents/%2e%2e/avatars/x",
      "sign/documents/.%2e/avatars/x",
      "sign/documents/%2e./avatars/x",
      "sign/documents/%2E%2E/avatars/x",
      "sign/documents/a/../../avatars/x",
      "sign/documents/./x",
      "sign/documents/a//x",
      "sign/documents/a%5c..%5cavatars/x",
      "sign/documents/a\\..\\avatars/x",
      "sign/documents/a%2f..%2favatars/x",
      "sign/documents/%zz/x",
      "upload/sign/documents/%2e%2e/avatars/x",
    ):
      assert resolve_upstream_storage_url(evil, q("token=t")) == StorageProxyResolution(ok=False, reason="unsupported_path"), evil

  def test_still_accepts_real_keys_with_spaces_non_ascii_and_dots_inside_names(self) -> None:
    assert resolve_upstream_storage_url("sign/documents/co-1/user-1/faktura%20maj%20%C3%A5r.2026.pdf", q("token=t")).ok is True

  def test_requires_the_signed_token(self) -> None:
    assert resolve_upstream_storage_url("sign/documents/a.pdf", []) == StorageProxyResolution(ok=False, reason="missing_token")

  def test_reports_an_unconfigured_storage_host_instead_of_guessing(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "API_BASE_URL", "")
    assert resolve_upstream_storage_url("sign/documents/a.pdf", q("token=t")) == StorageProxyResolution(ok=False, reason="storage_unconfigured")


async def stream(chunks: list[bytes]) -> AsyncIterator[bytes]:
  for chunk in chunks:
    yield chunk


class TestReadBodyWithCap:
  @pytest.mark.asyncio
  async def test_concatenates_a_body_under_the_cap(self) -> None:
    assert await read_body_with_cap(stream([b"%PDF", b"-1.4"]), 100) == b"%PDF-1.4"

  @pytest.mark.asyncio
  async def test_returns_none_as_soon_as_the_running_total_passes_the_cap_without_draining_the_rest(self) -> None:
    pulled = 0

    async def endless() -> AsyncIterator[bytes]:
      nonlocal pulled
      while True:
        pulled += 1
        yield bytes(1024)

    assert await read_body_with_cap(endless(), 4096) is None
    assert pulled < 10

  @pytest.mark.asyncio
  async def test_treats_a_missing_body_as_empty(self) -> None:
    assert await read_body_with_cap(None, 10) == b""
