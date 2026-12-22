"""Port of src/lib/core/documents/__tests__/storage-proxy.test.ts (20 cases) against api.bookkeeping.storage_proxy.

Accounted's two origins were NEXT_PUBLIC_SUPABASE_URL (the storage host the signed URLs live on) and NEXT_PUBLIC_APP_URL
(the app serving /api/storage). In Fortknox both are the API (FORTKNOX_API_BASE_URL): the signed URLs are the API's
own and so is the /storage proxy. The tests set API_BASE_URL to the storage origin and pass the app URL explicitly
where Accounted's differed, so the rewrite is still seen moving a URL between two origins.
"""

from collections.abc import AsyncIterator

import pytest
from api.bookkeeping.service import to_same_origin_storage_request
from api.bookkeeping.storage_proxy import StorageProxyResolution, read_body_with_cap, resolve_upstream_storage_url, storage_token_from_authorization
from api.common.whatwg_url import url_pathname, url_search
from api.settings import settings
from api.tests.port_manifest import behind_pin

STORAGE = "https://pwxtzglxptnnvjrpixpg.supabase.co"
APP = "https://app.accounted.se"
TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJ1cmwiOiJkb2N1bWVudHMveCJ9.c2ln"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
UPLOAD_URL = f"{STORAGE}/storage/v1/object/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf?token={TOKEN}"
DOWNLOAD_URL = f"{STORAGE}/storage/v1/object/sign/documents/co-1/user-1/kvitto.pdf?token={TOKEN}&download="


@pytest.fixture(autouse=True)
def storage_origin(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "API_BASE_URL", STORAGE)


def q(query: str) -> list[tuple[str, str]]:
  """new URLSearchParams(query), as the route hands it over (decoded pairs, blanks kept)."""
  from urllib.parse import parse_qsl

  return parse_qsl(query, keep_blank_values=True)


@behind_pin("files", "src/lib/core/documents/storage-proxy.ts", "the token moves into the Authorization header")
class TestToSameOriginStorageRequest:
  def test_moves_a_signed_upload_url_onto_the_app_origin_and_the_token_into_the_authorization_header(self) -> None:
    assert to_same_origin_storage_request(UPLOAD_URL, APP) == {
      "url": f"{APP}/storage/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf",
      "headers": BEARER,
    }

  def test_keeps_every_other_query_parameter_of_a_signed_download_url_as_storage_spelled_it(self) -> None:
    assert to_same_origin_storage_request(DOWNLOAD_URL, APP) == {"url": f"{APP}/storage/sign/documents/co-1/user-1/kvitto.pdf?download=", "headers": BEARER}
    named = f"{STORAGE}/storage/v1/object/sign/documents/co-1/a.eml?download=brev%20maj.eml&token={TOKEN}"
    assert to_same_origin_storage_request(named, APP)["url"] == f"{APP}/storage/sign/documents/co-1/a.eml?download=brev%20maj.eml"

  def test_never_leaves_the_token_anywhere_in_the_rewritten_url(self) -> None:
    for signed in (UPLOAD_URL, DOWNLOAD_URL):
      url = to_same_origin_storage_request(signed, APP)["url"]
      assert TOKEN not in url
      assert "token" not in dict(q((url_search(url) or "").removeprefix("?")))

  def test_tolerates_a_trailing_slash_on_the_app_url(self) -> None:
    assert to_same_origin_storage_request(DOWNLOAD_URL, f"{APP}/")["url"].startswith(f"{APP}/storage/sign/")

  def test_hands_the_raw_signed_url_back_with_no_headers_when_the_app_has_no_public_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert to_same_origin_storage_request(UPLOAD_URL, "") == {"url": UPLOAD_URL, "headers": {}}
    monkeypatch.setattr(settings, "API_BASE_URL", "")
    assert to_same_origin_storage_request(UPLOAD_URL) == {"url": UPLOAD_URL, "headers": {}}

  def test_leaves_urls_on_other_hosts_other_buckets_unsigned_paths_and_token_less_links_alone_with_no_headers(self) -> None:
    for url in (
      "https://storage.example/upload?token=signed",
      f"{STORAGE}/storage/v1/object/sign/avatars/a.png?token=t",
      f"{STORAGE}/storage/v1/object/public/documents/a.pdf",
      f"{STORAGE}/storage/v1/object/sign/documents/a.pdf",
      "not a url",
    ):
      assert to_same_origin_storage_request(url, APP) == {"url": url, "headers": {}}, url

  def test_round_trips_the_proxy_rebuilds_the_signed_url_it_was_made_from(self) -> None:
    for signed in (UPLOAD_URL, DOWNLOAD_URL):
      request = to_same_origin_storage_request(signed, APP)
      path = (url_pathname(request["url"]) or "").removeprefix("/storage/")
      query = q((url_search(request["url"]) or "").removeprefix("?"))
      token = storage_token_from_authorization(request["headers"]["Authorization"])
      assert resolve_upstream_storage_url(path, query, token) == StorageProxyResolution(ok=True, url=signed)


@behind_pin("files", "src/lib/core/documents/storage-proxy.ts", "storageTokenFromAuthorization is a stub")
class TestStorageTokenFromAuthorization:
  def test_reads_the_token_of_a_bearer_credential_whatever_the_case_of_the_scheme(self) -> None:
    for header in (f"Bearer {TOKEN}", f"bearer {TOKEN}", f"  Bearer   {TOKEN} "):
      assert storage_token_from_authorization(header) == TOKEN, header

  def test_answers_none_for_no_header_another_scheme_or_a_malformed_value(self) -> None:
    for header in (None, "", "Bearer", "Bearer ", f"Basic {TOKEN}", TOKEN, f"Bearer {TOKEN} extra"):
      assert storage_token_from_authorization(header) is None, header


@behind_pin("files", "src/lib/core/documents/storage-proxy.ts", "the resolver takes the header token")
class TestResolveUpstreamStorageUrl:
  def test_rebuilds_the_upstream_signed_url_for_upload_and_download_paths_from_the_header_token(self) -> None:
    assert resolve_upstream_storage_url("upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf", [], "eyJ.sig") == StorageProxyResolution(
      ok=True, url=f"{STORAGE}/storage/v1/object/upload/sign/documents/co-1/user-1/pending/up-1/faktura%20maj.pdf?token=eyJ.sig"
    )
    assert resolve_upstream_storage_url("sign/documents/co-1/user-1/kvitto.pdf", q("download="), "eyJ.sig") == StorageProxyResolution(
      ok=True, url=f"{STORAGE}/storage/v1/object/sign/documents/co-1/user-1/kvitto.pdf?token=eyJ.sig&download="
    )

  def test_fails_closed_on_anything_that_is_not_a_signed_documents_bucket_object_path(self) -> None:
    unsupported = StorageProxyResolution(ok=False, reason="unsupported_path")
    for path in ("public/documents/a.pdf", "sign/avatars/a.png", "sign/documents/", "sign/documents/../bucket/x", "list/documents"):
      assert resolve_upstream_storage_url(path, [], "t") == unsupported, path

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
      assert resolve_upstream_storage_url(evil, [], "t") == StorageProxyResolution(ok=False, reason="unsupported_path"), evil

  def test_still_accepts_real_keys_with_spaces_non_ascii_and_dots_inside_names(self) -> None:
    assert resolve_upstream_storage_url("sign/documents/co-1/user-1/faktura%20maj%20%C3%A5r.2026.pdf", [], "t").ok is True

  def test_requires_the_signed_token(self) -> None:
    for token in (None, ""):
      assert resolve_upstream_storage_url("sign/documents/a.pdf", [], token) == StorageProxyResolution(ok=False, reason="missing_token")

  def test_refuses_a_token_in_the_query_string_with_or_without_one_in_the_header(self) -> None:
    for header_token in (None, "eyJ.sig"):
      # An empty value is still the parameter.
      for query in ("token=eyJ.sig", "download=&token="):
        assert resolve_upstream_storage_url("sign/documents/a.pdf", q(query), header_token) == StorageProxyResolution(ok=False, reason="token_in_url"), query

  def test_refuses_one_of_the_apps_own_credentials_sent_as_the_token_so_it_is_never_relayed_to_storage(self) -> None:
    for credential in ("gnubok_sk_abc123", "gnubok_sk_test_abc123", "gnubok_rt_abc123"):
      assert resolve_upstream_storage_url("sign/documents/a.pdf", [], credential) == StorageProxyResolution(ok=False, reason="api_key_as_token")

  def test_reports_an_unconfigured_storage_host_instead_of_guessing(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "API_BASE_URL", "")
    assert resolve_upstream_storage_url("sign/documents/a.pdf", [], "t") == StorageProxyResolution(ok=False, reason="storage_unconfigured")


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
