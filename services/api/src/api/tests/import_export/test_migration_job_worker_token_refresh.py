"""Port of src/extensions/general/arcim-migration/lib/__tests__/migration-job-worker-token-refresh.test.ts: a Fortnox token
that ends in the middle of a run is refreshed once; a reconnect is asked for only when Fortnox refuses the refresh, or the
token it just handed out.

Everything below the worker is real, as in the TS: resolve_consent and its refresh, the consent token seal, the Fortnox
client, the detail pass and its reading of a refusal. Only Fortnox (its API and token endpoint) is replaced."""

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from api.auth import rate_limit_http
from api.common import fetch as fetch_module
from api.migration_providers import provider_client, provider_data_fetcher
from api.migration_providers.consent_tokens import open_consent_token, seal_consent_token
from api.migration_providers.fortnox_mapper import map_fortnox_to_customer
from api.parties.rpc import RpcError
from api.settings import settings
from api.tests.import_export.migration_worker import MigrationJob
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

NUMBERS = ("1", "2", "3", "4")
_REAL = [
  (provider_client, "resolve_consent", provider_client.resolve_consent),
  (provider_data_fetcher, "fetch_migration_page", provider_data_fetcher.fetch_migration_page),
  (provider_data_fetcher, "hydrate_customers", provider_data_fetcher.hydrate_customers),
]


def listed(number: str) -> dict[str, Any]:
  return {"CustomerNumber": number, "Name": f"Kund {number}"}


@pytest.fixture(autouse=True)
def real_provider(job: MigrationJob, monkeypatch: pytest.MonkeyPatch) -> None:
  """The kit's provider fakes taken out again."""
  for module, name, real in _REAL:
    monkeypatch.setattr(module, name, real)
  monkeypatch.setattr(settings, "FORTNOX_CLIENT_ID", "client-id")
  monkeypatch.setattr(settings, "FORTNOX_CLIENT_SECRET", "client-secret")
  monkeypatch.setattr(rate_limit_http, "get_redis", lambda: None)


class Fortnox:
  """The first token answers `answers` requests and is then refused, as when its hour ends mid-run. The token endpoint swaps
  refresh-1 for a new pair, or refuses it; `elsewhere` is the token another request rotates to at that moment."""

  def __init__(
    self,
    job: MigrationJob,
    monkeypatch: pytest.MonkeyPatch,
    answers: int,
    *,
    grant_gone: bool = False,
    refuse_refreshed: bool = False,
    elsewhere: str | None = None,
  ) -> None:
    self.job, self.answers, self.grant_gone, self.refuse_refreshed, self.elsewhere = job, answers, grant_gone, refuse_refreshed, elsewhere
    self.live = {"access-1"}
    self.refreshes: list[str] = []
    monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(self.answer), timeout=None))

  async def answer(self, request: httpx.Request) -> httpx.Response:
    if str(request.url) == "https://apps.fortnox.se/oauth-v1/token":
      self.refreshes.append(parse_qs(request.content.decode())["refresh_token"][0])
      if self.grant_gone:
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Invalid refresh token"})
      if not self.refuse_refreshed:
        self.live.add("access-2")
      pair = {"access_token": "access-2", "refresh_token": "refresh-2"}
      return httpx.Response(200, json={**pair, "expires_in": 3600, "token_type": "bearer", "scope": "customer"})
    token = request.headers["Authorization"].removeprefix("Bearer ")
    if token == "access-1" and self.answers == 0 and token in self.live:
      self.live.remove(token)
      if self.elsewhere:
        self.live.add(self.elsewhere)
        await store(self.job, self.elsewhere, f"{self.elsewhere}-refresh")
    if token not in self.live:
      return httpx.Response(401, json={"message": "unauthorized"})
    if token == "access-1":
      self.answers -= 1
    if page := re.search(r"/customers\?page=(\d+)$", str(request.url)):
      meta = {"@TotalPages": 2, "@CurrentPage": int(page[1]), "@TotalResources": 4}
      return httpx.Response(200, json={"MetaInformation": meta, "Customers": [listed(n) for n in (NUMBERS[:2] if page[1] == "1" else NUMBERS[2:])]})
    if detail := re.search(r"/customers/(\d+)$", str(request.url)):
      return httpx.Response(200, json={"Customer": {**listed(detail[1]), "Type": "COMPANY", "Active": True}})
    return httpx.Response(404, json={"message": "not found"})


async def store(job: MigrationJob, access: str, refresh: str) -> None:
  await job.session.execute(
    text("UPDATE provider_consent_tokens SET access_token = :a, refresh_token = :r"), {"a": seal_consent_token(access), "r": seal_consent_token(refresh)}
  )


async def stored_token(job: MigrationJob) -> str:
  return open_consent_token((await job.session.execute(text("SELECT access_token FROM provider_consent_tokens"))).scalar_one())


async def start(job: MigrationJob, **over: Any) -> None:
  """The job on a consent whose token is stamped to last another minute."""
  await job.start("fortnox", "customers", **over)
  await job.session.execute(
    text("""INSERT INTO provider_consent_tokens (consent_id, provider, access_token, token_expires_at)
            SELECT consent_id, 'fortnox', 'unset', :expires FROM migration_jobs WHERE id = CAST(:job AS uuid)"""),
    {"job": job.id, "expires": datetime.now(UTC) + timedelta(minutes=1)},
  )
  await store(job, "access-1", "refresh-1")


async def importing(job: MigrationJob, *numbers: str) -> None:
  await start(job, phase="import")
  for number in numbers or NUMBERS:
    await job.chunk("customers", map_fortnox_to_customer(listed(number)))


class TestAFortnoxTokenThatEndsMidRun:
  async def test_is_refreshed_and_the_register_import_goes_on_instead_of_asking_for_a_reconnect(
    self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await importing(job)
    provider = Fortnox(job, monkeypatch, answers=2)
    await job.run()
    assert await job.is_(state="completed", error_code=None)
    assert await job.chunks() == dict.fromkeys(NUMBERS, "done")
    assert (provider.refreshes, await stored_token(job)) == (["refresh-1"], "access-2")
    assert job.logged("migration yielded") == []

  async def test_is_refreshed_when_it_ends_while_a_register_is_listed(self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch) -> None:
    await start(job)
    provider = Fortnox(job, monkeypatch, answers=1)
    await job.run()
    assert await job.is_(state="completed", error_code=None)
    assert await job.chunks() == dict.fromkeys(NUMBERS, "done")
    assert provider.refreshes == ["refresh-1"]

  @pytest.mark.parametrize(
    "refused",
    [
      pytest.param({"grant_gone": True}, id="still asks for a reconnect when Fortnox refuses the refresh: the grant is gone"),
      pytest.param({"refuse_refreshed": True}, id="asks for a reconnect when Fortnox refuses the refreshed token too, after one refresh"),
    ],
  )
  async def test_a_refresh_that_does_not_help(self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch, refused: dict[str, bool]) -> None:
    await importing(job)
    provider = Fortnox(job, monkeypatch, answers=2, **refused)
    await job.run()
    assert await job.is_(state="needs_attention", error_code="PROVIDER_AUTH_EXPIRED")
    # What was read before the refusal is kept.
    assert await job.chunks() == {"1": "done", "2": "done", "3": "pending", "4": "pending"}
    assert provider.refreshes == ["refresh-1"]

  async def test_takes_the_pair_another_request_rotated_meanwhile_without_rotating_it_again(self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch) -> None:
    await importing(job)
    provider = Fortnox(job, monkeypatch, answers=2, elsewhere="access-3")
    await job.run()
    assert await job.is_(state="completed", error_code=None)
    assert await job.chunks() == dict.fromkeys(NUMBERS, "done")
    # A second rotation would have spent the other request's refresh token.
    assert (provider.refreshes, await stored_token(job)) == ([], "access-3")

  async def test_rotates_nothing_too_late_in_the_run_to_save_the_pair_the_next_run_refreshes_and_finishes(
    self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await importing(job)
    provider = Fortnox(job, monkeypatch, answers=2)
    await job.run(20_000)
    assert await job.is_(state="queued", error_code=None, failures=0)
    assert await job.chunks() == {"1": "done", "2": "done", "3": "pending", "4": "pending"}
    assert (provider.refreshes, await stored_token(job)) == ([], "access-1")
    await job.run()
    assert await job.is_(state="completed", error_code=None)
    assert await job.chunks() == dict.fromkeys(NUMBERS, "done")
    assert provider.refreshes == ["refresh-1"]

  async def test_is_told_apart_from_a_consent_the_database_refuses_which_parks_the_job_without_a_refresh(
    self, job: MigrationJob, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await importing(job, "1", "2")
    provider = Fortnox(job, monkeypatch, answers=10)

    async def refused(*_args: Any) -> None:
      raise RpcError("PROVIDER_AUTH_EXPIRED", "P0001")

    job.instead["commit_provider_migration_records"] = refused
    await job.run()
    assert await job.is_(state="needs_attention", error_code="PROVIDER_AUTH_EXPIRED")
    assert provider.refreshes == []
