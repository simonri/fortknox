"""Port of src/lib/digital-mailboxes/__tests__/company-mailbox.test.ts. Kivra's sender client is a stand-in (kivra.ts comes with
channels.api.06, whose tests read what the match sends over HTTP); the company's identity, Redis and the limiter are replaced, as in
the TS."""

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth import rate_limit_http
from api.auth.rate_limit_http import RateLimitResult
from api.notifications.digital_mailboxes import company_mailbox, connect, providers
from api.notifications.digital_mailboxes.company_mailbox import kivra_company_mailbox_for_company, kivra_company_mailbox_match, read_kivra_match_tenant_key
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError
from sqlalchemy.ext.asyncio import AsyncSession

ORG = "4420059208"
SOLE_TRADER_ORG = "8507099805"
DOWN = DigitalMailboxApiError("kivra", "unavailable", "company match answered 500", 500)


class KivraSender:
  def __init__(self) -> None:
    self.answer: bool | Exception = False
    self.calls: list[tuple[str, str]] = []

  async def has_company_mailbox(self, tenant_key: str, org_number: str) -> bool:
    self.calls.append((tenant_key, org_number))
    await asyncio.sleep(0)
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


class Store:
  def __init__(self, fails: bool = False) -> None:
    self.kept: dict[str, str] = {}
    self.writes: list[tuple[str, str, int]] = []
    self.fails = fails

  async def get(self, key: str) -> str | None:
    if self.fails:
      raise ConnectionError("store down")
    return self.kept.get(key)

  async def set(self, key: str, value: str, *, ex: int) -> None:
    if self.fails:
      raise ConnectionError("store down")
    self.kept[key] = value
    self.writes.append((key, value, ex))


class World:
  """The deployment the question is asked in: open to everyone, with a tenant key, a sender client and no shared store."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.kivra = KivraSender()
    self.providers: dict[str, Any] = {"kivra": {"receiver": object(), "sender": self.kivra, "config": {}}}
    self.redis: Store | None = None
    self.allowed = True
    self.limited: list[dict[str, Any]] = []
    self.identity: Callable[[], dict[str, Any] | None] = lambda: identity()
    self.identity_reads = 0

    async def check_rate_limit(**asked: Any) -> RateLimitResult:
      self.limited.append(asked)
      return RateLimitResult(ok=self.allowed)

    async def load_company_identity(_session: AsyncSession, _company_id: UUID) -> dict[str, Any] | None:
      self.identity_reads += 1
      return self.identity()

    monkeypatch.setattr(providers, "get_digital_mailbox_providers", lambda: self.providers)
    monkeypatch.setattr(providers.settings, "DIGITAL_MAILBOX_COMPANY_IDS", "*")
    monkeypatch.setattr(providers.settings, "KIVRA_MATCH_TENANT_KEY", "tk")
    monkeypatch.setattr(rate_limit_http, "get_redis", lambda: self.redis)
    monkeypatch.setattr(rate_limit_http, "check_rate_limit", check_rate_limit)
    monkeypatch.setattr(connect, "load_company_identity", load_company_identity)


def identity(org_number: str | None = ORG, is_sandbox: bool = False) -> dict[str, Any]:
  return {"companyId": "c1", "name": "Test AB", "orgNumber": org_number, "addressLine1": None, "postalCode": None, "city": None, "isSandbox": is_sandbox}


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> World:
  company_mailbox.reset_kept_company_mailbox_answers()
  return World(monkeypatch)


C1, C2 = uuid4(), uuid4()


def test_the_tenant_key_is_none_while_empty_else_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
  for value, key in (("", None), ("  ", None), (" tk ", "tk")):
    monkeypatch.setattr(company_mailbox.settings, "KIVRA_MATCH_TENANT_KEY", value)
    assert read_kivra_match_tenant_key() == key


@pytest.mark.asyncio
class TestKivraCompanyMailboxMatch:
  async def test_is_has_when_kivra_lists_the_company_and_asks_for_exactly_that_number(self, world: World) -> None:
    world.kivra.answer = True
    assert await kivra_company_mailbox_match({"sender": world.kivra}, "tk", ORG) == "has"
    assert world.kivra.calls == [("tk", ORG)]

  async def test_is_none_when_kivra_does_not_list_it(self, world: World) -> None:
    assert await kivra_company_mailbox_match({"sender": world.kivra}, "tk", ORG) == "none"

  async def test_is_unknown_without_a_tenant_key_and_asks_nothing(self, world: World) -> None:
    assert await kivra_company_mailbox_match({"sender": world.kivra}, None, ORG) == "unknown"
    assert world.kivra.calls == []

  async def test_is_unknown_when_the_deployment_does_not_carry_kivra_sending(self) -> None:
    assert await kivra_company_mailbox_match(None, "tk", ORG) == "unknown"
    assert await kivra_company_mailbox_match({"sender": None}, "tk", ORG) == "unknown"

  async def test_is_unknown_for_a_sole_trader_or_a_missing_or_invalid_number_and_asks_nothing(self, world: World) -> None:
    for org_number in (SOLE_TRADER_ORG, None, "", "123"):
      assert await kivra_company_mailbox_match({"sender": world.kivra}, "tk", org_number) == "unknown", org_number
    assert world.kivra.calls == []

  @pytest.mark.parametrize("failure", [DOWN, DigitalMailboxApiError("kivra", "network", "company match: timed out")])
  async def test_is_unknown_when_the_provider_call_fails_or_times_out(self, world: World, failure: Exception) -> None:
    world.kivra.answer = failure
    assert await kivra_company_mailbox_match({"sender": world.kivra}, "tk", ORG) == "unknown"


@pytest.mark.asyncio
class TestKivraCompanyMailboxForCompany:
  async def test_asks_once_and_answers_has_or_none_for_a_company_that_has_not_connected_kivra(self, session: AsyncSession, world: World) -> None:
    world.kivra.answer = True
    assert await kivra_company_mailbox_for_company(session, C1, None) == "has"
    assert len(world.kivra.calls) == 1
    world.kivra.answer = False
    assert await kivra_company_mailbox_for_company(session, C2, {"receive_state": "ended"}) == "none"
    assert len(world.kivra.calls) == 2

  async def test_keeps_the_answer_per_company(self, session: AsyncSession, world: World) -> None:
    world.kivra.answer = True
    assert await kivra_company_mailbox_for_company(session, C1, None) == "has"
    world.kivra.answer = False
    for _ in range(2):
      assert await kivra_company_mailbox_for_company(session, C1, None) == "has"
    assert len(world.kivra.calls) == 1

  async def test_asks_again_once_the_kept_answer_has_run_out(self, session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_000_000.0
    monkeypatch.setattr(company_mailbox, "_now", lambda: now)
    assert await kivra_company_mailbox_for_company(session, C1, None) == "none"
    now += 9 * 60
    assert await kivra_company_mailbox_for_company(session, C1, None) == "none"
    assert len(world.kivra.calls) == 1
    now += 2 * 60
    world.kivra.answer = True
    assert await kivra_company_mailbox_for_company(session, C1, None) == "has"
    assert len(world.kivra.calls) == 2

  async def test_does_not_repeat_a_failed_call_at_once(self, session: AsyncSession, world: World) -> None:
    world.kivra.answer = DOWN
    assert await kivra_company_mailbox_for_company(session, C1, None) == "unknown"
    world.kivra.answer = True
    assert await kivra_company_mailbox_for_company(session, C1, None) == "unknown"
    assert len(world.kivra.calls) == 1

  async def test_shares_one_call_between_loads_that_arrive_together(self, world: World) -> None:
    world.kivra.answer = True

    async def ask() -> company_mailbox.CompanyMailboxMatch:
      return await kivra_company_mailbox_match(world.providers["kivra"], "tk", ORG)

    # Below the identity read: one session serves one load at a time.
    assert await asyncio.gather(*(company_mailbox._kept_or_asked("c1", ask) for _ in range(3))) == ["has", "has", "has"]
    assert len(world.kivra.calls) == 1

  async def test_answers_unknown_without_a_call_for_a_company_past_its_hourly_cap(self, session: AsyncSession, world: World) -> None:
    world.allowed = False
    world.kivra.answer = True
    assert await kivra_company_mailbox_for_company(session, C1, None) == "unknown"
    assert world.kivra.calls == []
    assert world.limited == [{"prefix": "kivra-company-match", "identifier": str(C1), "max_requests": 12, "window_ms": 3_600_000}]

  async def test_reads_and_keeps_the_answer_in_the_shared_store_when_the_deployment_has_one(self, session: AsyncSession, world: World) -> None:
    world.redis = Store()
    world.kivra.answer = True
    assert await kivra_company_mailbox_for_company(session, C1, None) == "has"
    assert world.redis.writes == [(f"kivra-company-mailbox:{C1}", "has", 6 * 60 * 60)]
    # Another process: nothing kept in memory, the shared store answers.
    company_mailbox.reset_kept_company_mailbox_answers()
    world.kivra.answer = False
    assert await kivra_company_mailbox_for_company(session, C1, None) == "has"
    assert len(world.kivra.calls) == 1
    company_mailbox.reset_kept_company_mailbox_answers()
    world.redis.kept[f"kivra-company-mailbox:{C1}"] = "garbage"
    assert await kivra_company_mailbox_for_company(session, C1, None) == "none"

  async def test_still_answers_when_the_shared_store_fails(self, session: AsyncSession, world: World) -> None:
    world.redis = Store(fails=True)
    world.kivra.answer = True
    assert await kivra_company_mailbox_for_company(session, C1, None) == "has"

  async def test_does_not_ask_while_kivra_is_connected_or_waiting_for_its_activation(self, session: AsyncSession, world: World) -> None:
    for state in ("active", "pending"):
      assert await kivra_company_mailbox_for_company(session, C1, {"receive_state": state}) is None
    assert (world.kivra.calls, world.identity_reads) == ([], 0)

  async def test_is_unknown_without_the_tenant_key_and_reads_nothing(self, session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(company_mailbox.settings, "KIVRA_MATCH_TENANT_KEY", "")
    assert await kivra_company_mailbox_for_company(session, C1, None) == "unknown"
    assert (world.kivra.calls, world.identity_reads) == ([], 0)

  async def test_does_not_ask_for_a_company_outside_the_rollout(self, session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(providers.settings, "DIGITAL_MAILBOX_COMPANY_IDS", "someone-else")
    assert await kivra_company_mailbox_for_company(session, C1, None) is None
    assert world.kivra.calls == []

  async def test_is_unknown_for_a_sole_trader_the_demo_company_a_missing_company_and_a_failed_read(self, session: AsyncSession, world: World) -> None:
    def fails() -> dict[str, Any] | None:
      raise RuntimeError("db")

    for read in (lambda: identity(SOLE_TRADER_ORG), lambda: identity(is_sandbox=True), lambda: None, fails):
      world.identity = read
      assert await kivra_company_mailbox_for_company(session, C1, None) == "unknown"
    assert (world.kivra.calls, world.limited) == ([], [])

  async def test_is_unknown_when_the_deployment_holds_no_kivra_sending_client(self, session: AsyncSession, world: World) -> None:
    world.providers["kivra"]["sender"] = None
    assert await kivra_company_mailbox_for_company(session, C1, None) == "unknown"
    assert world.limited == []
