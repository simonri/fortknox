"""Port of src/extensions/general/arcim-migration/lib/__tests__/migration-job-worker-token-refresh.test.ts: a Fortnox token
that ends in the middle of a run is refreshed once; a reconnect is asked for only when Fortnox refuses the refresh, or the
token it just handed out.

In the TS everything below the worker was real. The fake here stands at the surface of resolve_consent and the fetcher (a
token register and the provider's answers), which test_consent_resolution.py and test_provider_registers.py cover."""

import time
from typing import Any

import pytest
from api.common.execution_budget import ExecutionBudgetExceeded, current_execution_budget
from api.migration_providers.provider_data_fetcher import HydratedParties
from api.migration_providers.provider_errors import ConsentResolutionError, FortnoxApiError
from api.parties.rpc import RpcError
from api.tests.import_export.migration_worker import MigrationJob, customer_dto, page_of

pytestmark = pytest.mark.asyncio

NUMBERS = ("1", "2", "3", "4")


class Fortnox:
  """The first token answers `answers` requests and is then refused, as when its hour ends mid-run. A refresh spends the
  refresh token held; `elsewhere` is the pair another request rotates to at that moment."""

  def __init__(self, job: MigrationJob, answers: int, *, grant_gone: bool = False, refuse_refreshed: bool = False, elsewhere: str | None = None) -> None:
    self.job, self.answers, self.grant_gone, self.refuse_refreshed, self.elsewhere = job, answers, grant_gone, refuse_refreshed, elsewhere
    self.token, self.refresh_token = "access-1", "refresh-1"
    self.live = {"access-1"}
    self.refreshes: list[str] = []
    job.fakes.resolve_consent.answer = self.resolve
    job.fakes.fetch_migration_page.answer = self.page
    job.fakes.hydrate_customers.answer = self.detail

  def resolve(self, _company: str, _consent: str, *, rejected_access_token: str | None = None) -> dict[str, Any]:
    if rejected_access_token == self.token:
      budget = current_execution_budget()
      assert budget is not None
      if budget.deadline - time.time() * 1000 < 20_000:
        raise ExecutionBudgetExceeded("migration-credentials")
      self.refreshes.append(self.refresh_token)
      if self.grant_gone:
        raise ConsentResolutionError(401, "Token refresh failed")
      self.token, self.refresh_token = "access-2", "refresh-2"
      if not self.refuse_refreshed:
        self.live.add("access-2")
    return {"accessToken": self.token, "consent": {"provider": "fortnox", "org_number": "556000-0000"}}

  def _refusal(self, token: str) -> FortnoxApiError | None:
    if token == "access-1":
      if self.answers == 0 and token in self.live:
        self.live.remove(token)
        if self.elsewhere:
          self.token, self.refresh_token = self.elsewhere, f"{self.elsewhere}-refresh"
          self.live.add(self.elsewhere)
      self.answers -= 1
    return None if token in self.live else FortnoxApiError("Fortnox API error: 401", 401, '{"message":"unauthorized"}')

  def page(self, _provider: str, token: str, _company: Any, _resource: str, page: int, **_options: Any) -> dict[str, Any]:
    if refusal := self._refusal(token):
      raise refusal
    return page_of(*(customer_dto(n) for n in NUMBERS[(page - 1) * 2 : page * 2]), next_page=2 if page == 1 else None, total=4)

  def detail(self, _provider: str, token: str, _company: Any, listed: list[dict[str, Any]], _budget: float) -> HydratedParties:
    refusal = self._refusal(token)
    if refusal is None:
      return HydratedParties(listed)
    return HydratedParties(listed, frozenset(record["id"] for record in listed), {"abortedBy": "auth"}, refusal)


async def importing(job: MigrationJob, *numbers: str) -> None:
  await job.start("fortnox", "customers", phase="import")
  for number in numbers or NUMBERS:
    await job.chunk("customers", customer_dto(number))


class TestAFortnoxTokenThatEndsMidRun:
  async def test_is_refreshed_and_the_register_import_goes_on_instead_of_asking_for_a_reconnect(self, job: MigrationJob) -> None:
    await importing(job)
    provider = Fortnox(job, answers=2)
    await job.run()
    assert await job.is_(state="completed", error_code=None)
    assert await job.chunks() == dict.fromkeys(NUMBERS, "done")
    assert (provider.refreshes, provider.token) == (["refresh-1"], "access-2")
    assert job.logged("migration yielded") == []

  async def test_is_refreshed_when_it_ends_while_a_register_is_listed(self, job: MigrationJob) -> None:
    await job.start("fortnox", "customers")
    provider = Fortnox(job, answers=1)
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
  async def test_a_refresh_that_does_not_help(self, job: MigrationJob, refused: dict[str, bool]) -> None:
    await importing(job)
    provider = Fortnox(job, answers=2, **refused)
    await job.run()
    assert await job.is_(state="needs_attention", error_code="PROVIDER_AUTH_EXPIRED")
    # What was read before the refusal is kept.
    assert await job.chunks() == {"1": "done", "2": "done", "3": "pending", "4": "pending"}
    assert provider.refreshes == ["refresh-1"]

  async def test_takes_the_pair_another_request_rotated_meanwhile_without_rotating_it_again(self, job: MigrationJob) -> None:
    await importing(job)
    provider = Fortnox(job, answers=2, elsewhere="access-3")
    await job.run()
    assert await job.is_(state="completed", error_code=None)
    assert await job.chunks() == dict.fromkeys(NUMBERS, "done")
    # A second rotation would have spent the other request's refresh token.
    assert (provider.refreshes, provider.token) == ([], "access-3")

  async def test_rotates_nothing_too_late_in_the_run_to_save_the_pair_the_next_run_refreshes_and_finishes(self, job: MigrationJob) -> None:
    await importing(job)
    provider = Fortnox(job, answers=2)
    await job.run(20_000)
    assert await job.is_(state="queued", error_code=None, failures=0)
    assert await job.chunks() == {"1": "done", "2": "done", "3": "pending", "4": "pending"}
    assert (provider.refreshes, provider.token) == ([], "access-1")
    await job.run()
    assert await job.is_(state="completed", error_code=None)
    assert await job.chunks() == dict.fromkeys(NUMBERS, "done")
    assert provider.refreshes == ["refresh-1"]

  async def test_is_told_apart_from_a_consent_the_database_refuses_which_parks_the_job_without_a_refresh(self, job: MigrationJob) -> None:
    await importing(job, "1", "2")
    provider = Fortnox(job, answers=10)

    async def refused(*_args: Any) -> None:
      raise RpcError("PROVIDER_AUTH_EXPIRED", "P0001")

    job.instead["commit_provider_migration_records"] = refused
    await job.run()
    assert await job.is_(state="needs_attention", error_code="PROVIDER_AUTH_EXPIRED")
    assert provider.refreshes == []
