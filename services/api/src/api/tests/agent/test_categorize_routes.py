"""POST /agent/categorize and /agent/categorize/outcome, and the cron that reads ahead (agent.api.01): ports of
src/app/api/agent/categorize/{,outcome/,cron/}__tests__/route.test.ts. The model's pick is faked as the TS mocked it; the
transactions, stored reads and samples are real rows. The cron's "rejects an unauthorized caller" has no counterpart:
it is a scheduled actor, not a route."""

from collections.abc import Callable
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import categorize_endpoints, jobs
from api.agent.categorize import read as assistant_read
from api.agent.categorize.read import PlannedRead
from api.rate_limit.agent import AgentLimitResult
from api.settings import settings
from api.tests.agent import categorize_fakes
from api.tests.agent.categorize_fakes import CANDIDATE, Model, selection
from api.tests.agent.conftest import Calls, second_company
from api.tests.fixtures.pg import Seeded, insert_document, insert_transaction
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

pytestmark = pytest.mark.asyncio

URL = "/agent/categorize"


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


async def stored_reads(session: AsyncSession) -> list[Any]:
  return list(await session.execute(text("SELECT transaction_id, company_id, account, underlag_key, confidence FROM transaction_assistant_reads")))


class TestCategorize:
  @pytest.fixture(autouse=True)
  def model(self, monkeypatch: pytest.MonkeyPatch, ai_status: Callable[..., Any]) -> Model:
    monkeypatch.setattr(categorize_endpoints, "get_ai_status", ai_status(configured=True))
    return categorize_fakes.install(monkeypatch)

  @pytest_asyncio.fixture
  async def tx(self, session: AsyncSession, tenant: Seeded) -> str:
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, user_id, vat_registered) VALUES (:c, :u, true)
        ON CONFLICT (company_id) DO UPDATE SET vat_registered = true
      """),
      {"c": tenant.company_id, "u": tenant.user_id},
    )
    return str(await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-499, description="Biltema"))

  async def test_401_when_unauthenticated(self, anonymous: httpx.AsyncClient, model: Model) -> None:
    assert (await anonymous.post(URL, json={"transaction_id": str(uuid4())})).status_code == 401
    assert model.select.seen == []

  async def test_403_when_the_body_names_a_company_the_caller_is_not_in(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, tx: str, model: Model
  ) -> None:
    other = await second_company(session, tenant, role=None)
    assert (await client.post(URL, json={"transaction_id": tx, "company_id": str(other)})).status_code == 403
    assert model.select.seen == []

  async def test_reads_in_another_company_the_caller_is_in(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, tx: str, model: Model
  ) -> None:
    other = await second_company(session, tenant, "viewer")
    theirs = str(await insert_transaction(session, other, tenant.user_id))
    assert (await client.post(URL, json={"transaction_id": theirs, "company_id": str(other)})).status_code == 200
    assert model.candidates.seen[0][0][1] == str(other)
    assert (await client.post(URL, json={"transaction_id": tx, "company_id": str(other)})).status_code == 404

  async def test_429_when_rate_limited(self, client: httpx.AsyncClient, tx: str, model: Model, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(categorize_endpoints, "check_agent_rate_limit", Calls(AgentLimitResult(ok=False)))
    assert (await client.post(URL, json={"transaction_id": tx})).status_code == 429
    assert model.select.seen == []

  @pytest.mark.parametrize("body", [{}, {"transaction_id": "nope"}, {"document_id": "not-a-uuid"}, {"samples": 0}, {"samples": 6}, {"underlag": "x" * 24_001}])
  async def test_400_on_an_invalid_body(self, client: httpx.AsyncClient, tx: str, model: Model, body: dict[str, Any]) -> None:
    response = await client.post(URL, json={"transaction_id": tx, **body} if body else {})
    assert (response.status_code, response.json()) == (400, {"error": "Ogiltig förfrågan.", "type": "validation_error"})
    assert model.select.seen == []

  async def test_403_without_the_ai_capability(self, client: httpx.AsyncClient, tenant: Seeded, tx: str, model: Model, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = Calls(JSONResponse({"error": "pay"}, status_code=403))
    monkeypatch.setattr(categorize_endpoints, "require_capability", gate)
    assert (await client.post(URL, json={"transaction_id": tx})).status_code == 403
    assert gate.seen[0][0][1:] == (tenant.company_id, "ai")
    assert model.select.seen == []

  async def test_503_when_no_backend_is_configured(
    self, client: httpx.AsyncClient, tx: str, model: Model, monkeypatch: pytest.MonkeyPatch, ai_status: Callable[..., Any]
  ) -> None:
    monkeypatch.setattr(categorize_endpoints, "get_ai_status", ai_status(configured=False))
    response = await client.post(URL, json={"transaction_id": tx})
    assert (response.status_code, response.json()["code"]) == (503, "ai_unconfigured")
    assert model.select.seen == []

  async def test_404_when_the_transaction_is_not_the_companys(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, model: Model) -> None:
    theirs = await insert_transaction(session, await second_company(session, tenant), tenant.user_id)
    for row_id in (theirs, uuid4()):
      response = await client.post(URL, json={"transaction_id": str(row_id)})
      assert (response.status_code, response.json()) == (404, {"error": "Transaktionen hittades inte."})
    assert model.select.seen == []

  async def test_returns_the_selection_and_the_candidates(self, client: httpx.AsyncClient, tx: str, model: Model) -> None:
    response = await client.post(URL, json={"transaction_id": tx, "samples": 3, "underlag": "Biltema AB 499 kr"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["transaction_id"], data["account"], data["confidence"], data["candidates"]) == (tx, "5410", 0.86, [CANDIDATE])
    # A caller-supplied underlag is used verbatim (no server gather).
    assert model.underlag.seen == []
    [(_, asked)] = model.select.seen
    assert (asked["entity_type"], asked["vat_registered"], asked["underlag"], asked["samples"]) == ("aktiebolag", True, "Biltema AB 499 kr", 3)

  async def test_gathers_the_underlag_and_answers_the_stored_read_while_it_is_fresh(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, tx: str, model: Model
  ) -> None:
    document = await insert_document(session, tenant, None)
    first = (await client.post(URL, json={"transaction_id": tx})).json()["data"]
    assert model.select.seen[0][1]["underlag"] == "Kvitto: Biltema, totalt 499 SEK."
    [stored] = await stored_reads(session)
    assert (str(stored.transaction_id), stored.company_id, stored.account) == (tx, tenant.company_id, "5410")
    again = (await client.post(URL, json={"transaction_id": tx})).json()["data"]
    assert len(model.select.seen) == 1
    assert {key: again[key] for key in first if key != "agreement"} == {key: value for key, value in first.items() if key != "agreement"}
    # A receipt matched after the read makes it stale.
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = CAST(:t AS uuid)"), {"d": document, "t": tx})
    await client.post(URL, json={"transaction_id": tx})
    assert len(model.select.seen) == 2
    assert (await stored_reads(session))[0].underlag_key == str(document)

  async def test_reads_with_a_dialog_attached_document_keyed_on_it_and_never_stored(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, tx: str, model: Model
  ) -> None:
    document = str(uuid4())
    data = (await client.post(URL, json={"transaction_id": tx, "document_id": document})).json()["data"]
    assert model.underlag.seen[0][0][1:] == (str(tenant.company_id), tx, document)
    assert (data["underlag_key"], data["has_underlag"]) == (document, True)
    assert await stored_reads(session) == []

  async def test_a_failed_store_never_costs_the_caller_the_answer(self, client: httpx.AsyncClient, tx: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assistant_read, "store_read", Calls(IntegrityError("INSERT", {}, Exception("fk"))))
    assert (await client.post(URL, json={"transaction_id": tx})).json()["data"]["account"] == "5410"

  async def test_500_when_the_read_fails(self, client: httpx.AsyncClient, tx: str, model: Model) -> None:
    model.select.result = RuntimeError("model down")
    response = await client.post(URL, json={"transaction_id": tx})
    assert response.status_code == 500 and isinstance(response.json()["error"], str)


class TestOutcome:
  async def post(self, client: httpx.AsyncClient, **over: Any) -> httpx.Response:
    return await client.post(f"{URL}/outcome", json={"confidence": 0.9, "booked_account": "5410", **over})

  async def samples(self, session: AsyncSession) -> list[dict[str, Any]]:
    return [dict(row) for row in (await session.execute(text("SELECT * FROM categorize_calibration_samples"))).mappings()]

  async def test_401_when_unauthenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await self.post(anonymous)).status_code == 401

  @pytest.mark.parametrize("over", [{"confidence": 2}, {"confidence": None}, {"booked_account": ""}, {"model_confidence": "sure"}, {"source": "x" * 41}])
  async def test_400_on_an_invalid_body(self, client: httpx.AsyncClient, session: AsyncSession, over: dict[str, Any]) -> None:
    response = await self.post(client, **over)
    assert (response.status_code, response.json()) == (400, {"error": "Invalid body"})
    assert await self.samples(session) == []

  async def test_400_on_invalid_json(self, client: httpx.AsyncClient) -> None:
    assert (await client.post(f"{URL}/outcome", content=b"{")).json() == {"error": "Invalid JSON"}

  @pytest.mark.parametrize("role", [None, "invoicer"])
  async def test_403_without_membership(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, role: str | None) -> None:
    company_id = await second_company(session, tenant, role)
    assert (await self.post(client, company_id=str(company_id))).status_code == 403
    assert await self.samples(session) == []

  async def test_204_without_an_active_company(self, client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(categorize_endpoints, "assistant_company", Calls(None))
    assert (await self.post(client)).status_code == 204
    assert await self.samples(session) == []

  async def test_skips_sandbox_bookings(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, is_sandbox) VALUES (:c, :u, true) ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true"),
      {"c": tenant.company_id, "u": tenant.user_id},
    )
    assert (await self.post(client)).status_code == 204
    assert await self.samples(session) == []

  @pytest.mark.parametrize(("proposed", "booked", "correct"), [("5410", "5410", True), ("5410", "6110", False), (None, "5410", False)])
  async def test_logs_whether_the_proposed_account_was_booked_anonymously(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, proposed: str | None, booked: str, correct: bool
  ) -> None:
    response = await self.post(
      client, proposed_account=proposed, booked_account=booked, confidence=0.86, source="counterparty_template", model_confidence="high", amount=499
    )
    assert (response.status_code, response.content) == (204, b"")
    [sample] = await self.samples(session)
    assert (sample["proposed_account"], sample["booked_account"], sample["was_correct"]) == (proposed, booked, correct)
    assert (float(sample["confidence"]), sample["agreement"], sample["model_confidence"]) == (0.86, None, "high")
    assert sample["source"] == "counterparty_template"
    # Anonymous: no company, no user, no amount.
    assert {"company_id", "user_id", "amount"}.isdisjoint(sample)

  async def test_adds_no_sample_for_a_company_that_opted_out_of_pooling(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    pooling = Calls(False)
    monkeypatch.setattr(categorize_endpoints, "is_pooling_on", pooling)
    assert (await self.post(client, proposed_account="5410")).status_code == 204
    assert pooling.seen[0][0][1] == tenant.company_id
    assert await self.samples(session) == []

  async def test_a_failed_insert_never_reaches_the_user(self, client: httpx.AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "add", lambda _row: (_ for _ in ()).throw(IntegrityError("INSERT", {}, Exception("check"))))
    assert (await self.post(client)).status_code == 204


class TestCron:
  """The actor agent.categorize, every ten minutes."""

  @pytest.fixture(autouse=True)
  def plan(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, ai_status: Callable[..., Any]) -> Calls:
    plan = Calls([])
    monkeypatch.setattr(jobs, "AsyncSessionMaker", lambda: AsyncSession(bind=session.bind, join_transaction_mode="create_savepoint", expire_on_commit=False))
    monkeypatch.setattr(jobs, "get_ai_status", ai_status(configured=True))
    monkeypatch.setattr(settings, "ASSISTANT_READS_MODE", "")
    monkeypatch.setattr(assistant_read, "plan_assistant_reads", plan)
    return plan

  async def test_is_off_when_the_mode_is_off(self, plan: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ASSISTANT_READS_MODE", "off")
    assert await jobs.read_unbooked_transactions() == {"success": True, "skipped": True, "reason": "ASSISTANT_READS_MODE=off", "planned": 0}
    assert plan.seen == []

  async def test_skips_quietly_when_no_backend_is_configured(self, plan: Calls, monkeypatch: pytest.MonkeyPatch, ai_status: Callable[..., Any]) -> None:
    monkeypatch.setattr(jobs, "get_ai_status", ai_status(configured=False))
    assert await jobs.read_unbooked_transactions() == {"success": True, "skipped": True, "reason": "ai_unconfigured", "planned": 0}
    assert plan.seen == []

  async def test_reads_and_stores_each_planned_transaction_and_one_failure_does_not_stop_the_rest(
    self, session: AsyncSession, tenant: Seeded, plan: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    model = categorize_fakes.install(monkeypatch)
    txs = [str(await insert_transaction(session, tenant.company_id, tenant.user_id)) for _ in range(2)]
    plan.result = [
      PlannedRead(
        company_id=str(tenant.company_id),
        entity_type="aktiebolag",
        vat_registered=True,
        tx={
          "id": row_id,
          "company_id": str(tenant.company_id),
          "amount": -100,
          "description": "x",
          "document_id": None,
          "date": "2026-06-01",
          "currency": "SEK",
        },
      )
      for row_id in txs
    ]

    def pick(**_: Any) -> Any:
      if len(model.select.seen) == 1:
        raise RuntimeError("model down")
      return selection(account="6570", confidence=0.9)

    model.select.result = pick
    assert await jobs.read_unbooked_transactions() == {"success": True, "planned": 2, "succeeded": 1, "failed": 1}
    assert [(str(row.transaction_id), row.account) for row in await stored_reads(session)] == [(txs[1], "6570")]
    asked = model.select.seen[0][1]
    assert (asked["entity_type"], asked["vat_registered"], asked["samples"]) == ("aktiebolag", True, 2)
    assert plan.seen[0][1] == {"per_run": 25, "per_company": 8, "window_days": 45}
