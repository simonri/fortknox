"""Port of src/extensions/general/zettle/__tests__/api-client.test.ts, and what the token exchange reads off a real response."""

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common import utils
from api.settings import settings
from api.zettle import oauth
from api.zettle.api_client import ZETTLE_PAGE_SIZE, PurchasesPage, ZettleApiError, is_revoked_credentials_error, list_purchases_page


class ZettleHttp:
  """Zettle's side of `fetch`: the queued answers, their bodies unread as they are off the wire."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.answers: list[tuple[int, bytes] | Exception] = []
    self.calls: list[tuple[str, Any]] = []
    self.waits: list[float] = []

    async def fetch(url: str, init: Any = None) -> httpx.Response:
      self.calls.append((url, init))
      answer = self.answers.pop(0)
      if isinstance(answer, Exception):
        raise answer
      status, body = answer

      async def stream() -> AsyncIterator[bytes]:
        yield body

      return httpx.Response(status, content=stream())

    async def sleep(ms: float) -> None:
      self.waits.append(ms)

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    monkeypatch.setattr(utils, "sleep", sleep)


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> ZettleHttp:
  return ZettleHttp(monkeypatch)


async def first_page() -> PurchasesPage:
  return await list_purchases_page("token", start_date="2026-09-01", last_purchase_hash=None)


def test_treats_401_and_403_as_revoked_credentials() -> None:
  assert is_revoked_credentials_error(ZettleApiError("denied", 401))
  assert is_revoked_credentials_error(ZettleApiError("denied", 403))
  assert not is_revoked_credentials_error(ZettleApiError("oops", 500))
  assert not is_revoked_credentials_error(Exception("nope"))


@pytest.mark.asyncio
class TestListPurchasesPage:
  async def test_reads_an_empty_page_as_the_end_of_the_window(self, http: ZettleHttp) -> None:
    http.answers = [(200, b'{"purchases": [], "lastPurchaseHash": null}')]
    assert await first_page() == PurchasesPage(purchases=[], last_purchase_hash=None, has_more=False)
    [(url, init)] = http.calls
    assert url == "https://purchase.izettle.com/purchases/v2?startDate=2026-09-01&limit=100&descending=false"
    assert init["headers"]["Authorization"] == "Bearer token"

  async def test_reports_another_page_when_this_one_is_full_and_carries_a_hash(self, http: ZettleHttp) -> None:
    purchases = ", ".join(f'{{"purchaseUUID1": "p-{i}"}}' for i in range(ZETTLE_PAGE_SIZE))
    http.answers = [(200, f'{{"purchases": [{purchases}], "lastPurchaseHash": "h-1"}}'.encode()), (200, b'{"purchases": [{}], "lastPurchaseHash": "h-2"}')]
    page = await first_page()
    assert (len(page.purchases), page.last_purchase_hash, page.has_more) == (ZETTLE_PAGE_SIZE, "h-1", True)
    last = await list_purchases_page("token", start_date="2026-09-01", last_purchase_hash="h-1")
    assert http.calls[1][0].endswith("&lastPurchaseHash=h-1")
    assert (last.last_purchase_hash, last.has_more) == ("h-2", False)

  # An empty page moves the cursor to the run start: an unreadable 200 must fail the run instead of passing for one (accounted#115).
  @pytest.mark.parametrize("body", [b"<html>maintenance</html>", b'{"data": {"purchases": []}}'], ids=["not JSON", "no purchases list"])
  async def test_raises_on_a_200_that_is_no_page(self, http: ZettleHttp, body: bytes) -> None:
    http.answers = [(200, body)]
    with pytest.raises(ZettleApiError) as refused:
      await first_page()
    assert (refused.value.status, refused.value.code) == (200, "invalid_body")

  async def test_retries_a_busy_or_unreachable_api_with_a_backoff(self, http: ZettleHttp) -> None:
    http.answers = [(503, b""), OSError("reset"), (200, b'{"purchases": []}')]
    assert (await first_page()).purchases == []
    assert http.waits == [1000, 3000]

  async def test_gives_up_after_the_last_wait(self, http: ZettleHttp) -> None:
    http.answers = [(429, b""), (429, b""), (429, b"")]
    with pytest.raises(ZettleApiError, match="Zettle API 429"):
      await first_page()
    http.answers = [OSError("reset")] * 3
    with pytest.raises(ZettleApiError, match="Zettle request failed: reset") as unreachable:
      await first_page()
    assert unreachable.value.status == 0

  async def test_does_not_retry_a_refusal(self, http: ZettleHttp) -> None:
    http.answers = [(401, b"")]
    with pytest.raises(ZettleApiError) as refused:
      await first_page()
    assert (refused.value.status, http.waits) == (401, [])


@pytest.mark.asyncio
async def test_the_token_exchange_reads_the_body_off_the_wire(http: ZettleHttp, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "ZETTLE_CLIENT_ID", "cid")
  monkeypatch.setattr(settings, "ZETTLE_CLIENT_SECRET", "csecret")
  http.answers = [
    (200, b'{"access_token": "a", "refresh_token": "r", "expires_in": 60}'),
    (200, b'{"uuid": "u", "organizationUuid": "org-1"}'),
    (400, b"invalid_grant"),
  ]
  assert (await oauth.refresh_access_token("old")).refresh_token == "r"
  assert (await oauth.fetch_user_self("a")).organization_uuid == "org-1"
  with pytest.raises(oauth.ZettleOAuthError, match="Zettle token exchange failed: 400 invalid_grant"):
    await oauth.refresh_access_token("old")
