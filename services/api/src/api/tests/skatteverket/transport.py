"""The Skatteverket transport tests' line: api_client called directly with a stored token, every request recorded as it was sent. The
TS suites mocked the token store, the OAuth client and the audit writer; here all three are the real ones, and only the network is
faked."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.skatteverket import token_store
from api.skatteverket.api_client import SYSTEM_AUTH, SkatteverketAuthError, SkvAuditTarget, SkvAuth, skv_request_with_auth
from api.skatteverket.token_store import SkatteverketTokens, StoredSkatteverketTokens
from api.tests.skatteverket.world import World, answer
from sqlalchemy import text

type Step = Callable[[], Awaitable[Any]]


class Line:
  def __init__(self, world: World, company_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    self.world = world
    self.session = world.session
    self.company_id = company_id
    self.user_id = str(world.user.id)
    self.user = SkvAuth("user", self.user_id, company_id)
    self.sent: list[tuple[str, dict[str, Any]]] = []
    self.reads = 0
    self.before_read: dict[int, Step] = {}
    get_tokens = token_store.get_tokens

    async def fetch(url: str, init: dict[str, Any] | None = None) -> httpx.Response:
      self.sent.append((url, init or {}))
      return await world.skv.fetch(url, init)

    async def counted_read(*args: Any) -> StoredSkatteverketTokens | None:
      self.reads += 1
      if step := self.before_read.get(self.reads):
        await step()
      return await get_tokens(*args)

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    monkeypatch.setattr(token_store, "get_tokens", counted_read)

  @property
  def headers(self) -> dict[str, str]:
    """The headers of the last request."""
    headers: dict[str, str] = self.sent[-1][1]["headers"]
    return headers

  def answers(self, status: int, body: Any = "", headers: dict[str, str] | None = None) -> None:
    self.world.skv.on("", answer(body, status, headers))

  def refresh_answers(self, status: int, body: str, then: Step | None = None) -> None:
    """Skatteverket's (or the broker's) token endpoint; `then` is what another process does meanwhile."""

    async def reply(_call: Any) -> httpx.Response:
      if then:
        await then()
      return answer(body, status)

    self.world.skv.on("/token", reply)

  async def store(
    self,
    access: str = "test-access",
    refresh: str = "test-refresh",
    *,
    expires_in: timedelta = timedelta(hours=1),
    refresh_count: int = 0,
    stored_ago: timedelta = timedelta(0),
  ) -> str:
    """Replace the stored token, as a login or another process's refresh does; answers the new row's id."""
    expires_at = round((datetime.now(UTC) + expires_in).timestamp() * 1000)
    row_id = await token_store.store_tokens(
      self.session, self.user_id, SkatteverketTokens(access, refresh, expires_at, refresh_count, "momsdeklaration"), self.company_id
    )
    await self.session.execute(text("UPDATE skatteverket_tokens SET created_at = :at WHERE id = :id"), {"at": datetime.now(UTC) - stored_ago, "id": row_id})
    return row_id

  async def request(
    self, auth: SkvAuth | None = None, method: str = "GET", path: str = "/x", body: Any = None, *, endpoint: str = "test", **options: str
  ) -> httpx.Response:
    auth = auth or self.user
    audit = SkvAuditTarget(endpoint, self.company_id, self.user_id if auth.mode == "user" else None)
    return await skv_request_with_auth(self.session, auth, method, path, audit, body, **options)

  async def refusal(self, auth: SkvAuth | None = None, path: str = "/x", **options: str) -> SkatteverketAuthError:
    with pytest.raises(SkatteverketAuthError) as refused:
      await self.request(auth, path=path, **options)
    return refused.value

  async def system_refusal(self) -> SkatteverketAuthError:
    return await self.refusal(SYSTEM_AUTH)


async def open_line(world: World, monkeypatch: pytest.MonkeyPatch) -> Line:
  world.configure(
    SKATTEVERKET_API_BASE_URL="https://api.test.example/x",
    SKATTEVERKET_AGD_PERIOD_API_BASE_URL="",
    SKATTEVERKET_SYSTEM_APIGW_CLIENT_ID="",
    SKATTEVERKET_SYSTEM_APIGW_CLIENT_SECRET="",
    SKATTEVERKET_SYSTEM_AUTH_MODE="off",
    SKATTEVERKET_DISABLED="",
    CONNECTOR_KEY="",
    CONNECT_SKV_CANARY_COMPANIES="",
  )
  return Line(world, await world.company("5560000001"), monkeypatch)
