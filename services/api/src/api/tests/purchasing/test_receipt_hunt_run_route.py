"""Ports of src/app/api/receipt-hunt/run/__tests__/route.test.ts (13) and route-auth.test.ts (6): POST /receipt-hunt/run.

Both TS files mocked huntCompany and requireCapability, as `Hunt` does here (hunt.hunt_company and the route's
require_capability). route.test.ts stubbed withRouteContext and gave a test its own Redis double; here every request
runs through the real route context (the authenticated test user, owner of the active company), and `Hunt.redis` is
the limiter's Redis (rate_limit_http.get_redis) with check_rate_limit faked, as the TS mocked rate-limit-http. No
Redis unless a case gives one: the slot is then not claimed and the budget not counted, the local and self-hosted
shape. route-auth.test.ts pinned the session, MFA and company checks in front of a mailbox search.
"""

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.ai.call_limit import current_ai_deadline
from api.auth import rate_limit_http
from api.auth.identity import Factor, InMemoryIdentityProvider, set_identity_provider
from api.auth.session_gate import api_session_gate
from api.expenses import receipt_hunt_endpoints
from api.expenses.receipt_hunt import hunt
from api.models.user import User
from api.settings import settings
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.conftest import set_role
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

pytestmark = pytest.mark.asyncio

URL = "/receipt-hunt/run"


class FakeRedis:
  """The two calls the lease makes: SET NX PX and the compare-and-delete script."""

  def __init__(self, set_answer: Any) -> None:
    self.set_answer = set_answer
    self.set_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    self.eval_calls: list[tuple[Any, ...]] = []

  async def set(self, *args: Any, **kwargs: Any) -> Any:
    self.set_calls.append((args, kwargs))
    return self.set_answer

  async def eval(self, *args: Any) -> Any:
    self.eval_calls.append(args)
    return 1


@dataclass
class Hunt:
  answer: Any = field(
    default_factory=lambda: {
      "companyId": "co-1",
      "candidates": 20,
      "poolSize": 5,
      "proposed": 2,
      "mail": {"searchable": 20, "searched": 8, "withCandidates": 3, "ingested": 3, "candidates": []},
    }
  )
  calls: list[tuple[Any, ...]] = field(default_factory=list)
  blocked: Any = None
  capability_calls: list[tuple[Any, ...]] = field(default_factory=list)
  redis: FakeRedis | None = None
  budget: Any = None
  budget_calls: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def hunt_fake(monkeypatch: pytest.MonkeyPatch) -> Hunt:
  h = Hunt()

  async def hunt_company(*args: Any) -> Any:
    h.calls.append(args)
    if isinstance(h.answer, BaseException):
      raise h.answer
    return h.answer

  async def require_capability(*args: Any) -> Any:
    h.capability_calls.append(args)
    return h.blocked

  async def check_rate_limit(**kwargs: Any) -> Any:
    h.budget_calls.append(kwargs)
    return h.budget or rate_limit_http.RateLimitResult(ok=True)

  monkeypatch.setattr(hunt, "hunt_company", hunt_company)
  monkeypatch.setattr(receipt_hunt_endpoints, "require_capability", require_capability)
  monkeypatch.setattr(rate_limit_http, "get_redis", lambda: h.redis)
  monkeypatch.setattr(rate_limit_http, "check_rate_limit", check_rate_limit)
  return h


def options(h: Hunt) -> dict[str, Any]:
  return h.calls[0][3]


# ── route.test.ts


async def test_refuses_an_unauthenticated_caller(app: FastAPI, hunt_fake: Hunt) -> None:
  res = await anonymous(app, "POST", URL)
  assert res.status_code == 401
  assert hunt_fake.calls == []


async def test_refuses_a_company_without_the_tier_that_reads_pdfs(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  # Fetching receipts nobody can extract an amount from would file documents that can never pair.
  hunt_fake.blocked = JSONResponse({"error": "capability_blocked"}, status_code=402)
  res = await client.post(URL)
  assert res.status_code == 402
  assert hunt_fake.calls == []
  assert hunt_fake.capability_calls[0][1:] == (company, "ai")


async def test_searches_the_mailboxes_which_the_nightly_run_still_does_not(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  await client.post(URL)
  assert options(hunt_fake)["searchMail"] is True


async def test_bounds_the_pass_so_one_press_cannot_run_past_the_function_timeout(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  await client.post(URL)
  assert options(hunt_fake)["mailSearchLimit"] > 0
  assert options(hunt_fake)["maxReceipts"] > 0


async def test_ends_every_model_call_of_the_press_before_the_pass_is_over(
  client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(receipt_hunt_endpoints, "time", SimpleNamespace(time=lambda: 1_000.0))
  model_stops: list[float | None] = []

  async def hunt_company(*_args: Any) -> Any:
    model_stops.append(current_ai_deadline())
    return {"companyId": "co-1", "candidates": 0, "poolSize": 0, "proposed": 0}

  monkeypatch.setattr(hunt, "hunt_company", hunt_company)
  assert (await client.post(URL)).status_code == 200
  # 240 s into a 300 s pass.
  assert model_stops == [1_240_000]


async def test_reports_what_is_left_so_pressing_again_is_an_informed_choice(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  data = (await client.post(URL)).json()["data"]
  assert {k: data[k] for k in ("searched", "fetched", "proposed")} == {"searched": 8, "fetched": 3, "proposed": 2}
  # 20 purchases without a receipt, 8 looked at.
  assert data["remaining"] == 12


async def test_never_counts_purchases_the_search_does_not_look_for_as_left(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  # 30 purchases lack a receipt, but 10 are salary and tax runs, which the search skips.
  hunt_fake.answer = {
    "companyId": "co-1",
    "candidates": 30,
    "poolSize": 0,
    "proposed": 0,
    "mail": {"searchable": 20, "searched": 8, "withCandidates": 0, "ingested": 0, "candidates": []},
  }
  data = (await client.post(URL)).json()["data"]
  assert data["remaining"] == 12
  assert data["purchasesWithoutReceipt"] == 30


async def test_never_reports_negative_work_remaining(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  hunt_fake.answer = {
    "companyId": "co-1",
    "candidates": 3,
    "poolSize": 0,
    "proposed": 0,
    "mail": {"searchable": 3, "searched": 8, "withCandidates": 0, "ingested": 0, "candidates": []},
  }
  assert (await client.post(URL)).json()["data"]["remaining"] == 0


async def test_survives_a_company_with_no_mailbox_connected(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  # The mail leg is absent rather than failing.
  hunt_fake.answer = {"companyId": "co-1", "candidates": 4, "poolSize": 2, "proposed": 1}
  res = await client.post(URL)
  assert res.status_code == 200
  data = res.json()["data"]
  assert (data["searched"], data["fetched"]) == (0, 0)


# One pass at a time, and a daily budget


async def test_answers_409_while_another_pass_holds_the_company_and_does_not_hunt(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  hunt_fake.redis = FakeRedis(None)
  res = await client.post(URL)
  assert res.status_code == 409
  assert res.json()["code"] == "RECEIPT_HUNT_IN_PROGRESS"
  assert res.json()["error"] == "Kvittojakten letar redan i det här företaget. Vänta tills den är klar."
  assert hunt_fake.calls == []


async def test_claims_the_slot_for_the_company_with_an_expiry_and_frees_it_after_the_pass(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  redis = hunt_fake.redis = FakeRedis(True)
  res = await client.post(URL)
  assert res.status_code == 200
  (key, run_id), kwargs = redis.set_calls[0]
  assert key == f"receipt-hunt:lease:{company}"
  assert kwargs["nx"] is True
  assert kwargs["px"] > 300_000
  # Compare-and-delete with this run's id, so a later run's slot survives.
  assert len(redis.eval_calls) == 1
  script, numkeys, eval_key, eval_run_id = redis.eval_calls[0]
  assert isinstance(script, str)
  assert (numkeys, eval_key, eval_run_id) == (1, f"receipt-hunt:lease:{company}", run_id)
  # The run id the slot was claimed with is the one the hunt ran under.
  assert hunt_fake.calls[0][2] == run_id


async def test_frees_the_slot_even_when_the_pass_throws(app: FastAPI, client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  redis = hunt_fake.redis = FakeRedis(True)
  hunt_fake.answer = RuntimeError("gmail down")
  # The TS handler rejected; here the route context answers the uncaught error with a 500.
  res = await client.post(URL)
  assert res.status_code == 500
  assert len(redis.eval_calls) == 1


async def test_answers_the_limiter_429_once_the_day_is_spent_frees_the_slot_and_does_not_hunt(
  client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt
) -> None:
  redis = hunt_fake.redis = FakeRedis(True)
  hunt_fake.budget = rate_limit_http.RateLimitResult(
    ok=False, response=JSONResponse({"error": "För många förfrågningar. Försök igen om en stund."}, status_code=429)
  )
  res = await client.post(URL)
  assert res.status_code == 429
  assert hunt_fake.calls == []
  assert len(redis.eval_calls) == 1
  budget = hunt_fake.budget_calls[0]
  assert (budget["identifier"], budget["max_requests"], budget["window_ms"]) == (str(company), 40, 86_400_000)
  assert budget["prefix"] == "receipt-hunt-day"


# ── route-auth.test.ts: who may press, through the real route context


@pytest.fixture
def idp(monkeypatch: pytest.MonkeyPatch) -> Any:
  """A hosted deployment with forced enrolment off and a fresh identity provider (the auth tests' baseline)."""
  provider = InMemoryIdentityProvider()
  set_identity_provider(provider)
  monkeypatch.setattr(settings, "SELF_HOSTED", "")
  monkeypatch.setattr(settings, "REQUIRE_MFA", "false")
  yield provider
  set_identity_provider(None)


async def test_answers_401_without_a_session_and_searches_no_mailbox(app: FastAPI, hunt_fake: Hunt) -> None:
  res = await anonymous(app, "POST", URL)
  assert res.status_code == 401
  assert hunt_fake.calls == []


async def test_answers_403_for_a_session_that_has_not_completed_mfa(app: FastAPI, client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt, idp: Any) -> None:
  # A user with a verified factor on an AAL1 session (the session gate in front refuses first; the route's own
  # require_auth is what this pins, as the api-keys route test does).
  idp.add_user("auth0|test-user", "test@example.com", factors=[Factor(id="f1", factor_type="totp", status="verified")])
  app.dependency_overrides[api_session_gate] = lambda: None
  try:
    res = await client.post(URL)
  finally:
    app.dependency_overrides.pop(api_session_gate, None)
  assert res.status_code == 403
  assert hunt_fake.calls == []


async def test_answers_403_to_a_viewer_a_press_files_documents_and_stages_proposals(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, hunt_fake: Hunt
) -> None:
  await set_role(session, company, user.id, "viewer")
  res = await client.post(URL)
  assert res.status_code == 403
  assert hunt_fake.calls == []


async def test_searches_nothing_without_a_company_to_search_for(client: httpx.AsyncClient, session: AsyncSession, user: User, hunt_fake: Hunt) -> None:
  # The user belongs to no company, so none resolves as active.
  await session.execute(text("DELETE FROM company_members WHERE user_id = :u"), {"u": user.id})
  res = await client.post(URL)
  assert res.status_code >= 400
  assert hunt_fake.calls == []


async def test_runs_one_bounded_pass_for_the_resolved_company(client: httpx.AsyncClient, session: AsyncSession, company: UUID, hunt_fake: Hunt) -> None:
  hunt_fake.answer = {
    "companyId": "co-1",
    "candidates": 4,
    "poolSize": 1,
    "proposed": 1,
    "mail": {"searched": 4, "withCandidates": 1, "ingested": 1, "searchFailures": 0, "candidates": []},
  }
  res = await client.post(URL)
  assert res.status_code == 200
  data = res.json()["data"]
  assert (data["fetched"], data["remaining"]) == (1, 0)
  client_arg, company_arg, _, opts = hunt_fake.calls[0]
  # The TS handed huntCompany the service client; here the request's session, every hunt query naming the company.
  assert client_arg is not None
  assert company_arg == str(company)
  assert opts["searchMail"] is True


async def test_takes_no_input_a_body_cannot_widen_the_per_press_bounds(client: httpx.AsyncClient, company: UUID, hunt_fake: Hunt) -> None:
  # The route reads nothing from the request: the limits are the server's, whatever is sent.
  await client.post(URL)
  bounds = hunt_fake.calls[0][3]
  hunt_fake.calls.clear()
  await client.post(URL, json={"maxReceipts": 1000, "maxMails": 100000, "mailSearchLimit": 1000, "companyId": "other"})
  _, company_arg, _, opts = hunt_fake.calls[0]
  assert company_arg == str(company)
  assert opts == bounds
