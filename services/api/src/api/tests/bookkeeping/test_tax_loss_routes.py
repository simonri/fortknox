"""Port of src/app/api/bookkeeping/tax-loss-carryforwards/__tests__/route.test.ts (list, save, one year, proposal). The
register is the closing module's and stubbed here; the TS mocked the same functions."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.closing import loss_carryforward
from api.closing import service as closing
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

PATH = "/bookkeeping/tax-loss-carryforwards"
PERIOD = "00000000-0000-4000-8000-000000000026"
YEAR = {"tax_loss_carryforward_id": "tlc-1", "fiscal_period_id": PERIOD, "brought_forward": 100_000, "carried_forward": 40_000, "warnings": []}
BODY = {"fiscal_period_id": PERIOD, "brought_forward": 100_000, "source": "tax_assessment", "result_before_deficit": 60_000}


def refused(code: str) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code)


class TestList:
  async def test_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answers(monkeypatch, loss_carryforward, "list_loss_carryforwards")
    assert (await anonymous(app, "GET", PATH)).status_code == 401
    assert calls == []

  async def test_403_while_the_switch_leaves_the_company_out(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, loss_carryforward, "list_loss_carryforwards", refused("LOSS_CARRYFORWARD_UNAVAILABLE"))
    res = await client.get(PATH)
    assert (res.status_code, error_code(res)) == (403, "LOSS_CARRYFORWARD_UNAVAILABLE")

  async def test_lists_the_register_for_the_active_company(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    contexts: list[Any] = []

    async def fake(ctx: Any) -> OperationOutcome:
      contexts.append(ctx)
      return OperationOutcome(ok=True, data={"tax_loss_carryforwards": [YEAR]})

    monkeypatch.setattr(loss_carryforward, "list_loss_carryforwards", fake)
    res = await client.get(PATH)
    assert res.status_code == 200
    assert res.json()["data"]["tax_loss_carryforwards"] == [YEAR]
    assert [c.company_id for c in contexts] == [company]


class TestSave:
  @pytest.fixture
  def save(self, monkeypatch: pytest.MonkeyPatch) -> Any:
    """saveLossCarryforward replaced: `answer` is its outcome, `calls` what it was asked."""

    class Save:
      answer: OperationOutcome | None = None
      calls: list[tuple[Any, dict[str, Any], bool]] = []

    fake_save = Save()
    fake_save.calls = []

    async def fake(ctx: Any, input_: dict[str, Any], *, dry_run: bool = False) -> Any:
      fake_save.calls.append((ctx, input_, dry_run))
      return fake_save.answer

    monkeypatch.setattr(loss_carryforward, "save_loss_carryforward", fake)
    return fake_save

  async def test_401_when_not_authenticated(self, app: FastAPI, save: Any) -> None:
    assert (await anonymous(app, "POST", PATH, json=BODY)).status_code == 401
    assert save.calls == []

  async def test_400_for_a_negative_deficit_an_unknown_source_an_unknown_field_or_an_empty_ownership_change(
    self, client: httpx.AsyncClient, company: UUID, save: Any
  ) -> None:
    for change in (
      {"brought_forward": -1},
      {"source": "guess"},
      {"extra": True},
      {"ownership_change": {"date": "2026-06-01", "amount_block": False, "group_block": False}},
    ):
      assert (await client.post(PATH, json={**BODY, **change})).status_code == 400
    assert save.calls == []

  async def test_404_for_a_fiscal_period_the_company_does_not_have(self, client: httpx.AsyncClient, company: UUID, save: Any) -> None:
    save.answer = refused("FISCAL_PERIOD_NOT_FOUND")
    assert (await client.post(PATH, json=BODY)).status_code == 404

  async def test_422_with_the_swedish_reason_when_the_sparrar_exceed_4_14_a(self, client: httpx.AsyncClient, company: UUID, save: Any) -> None:
    save.answer = refused("LOSS_CARRYFORWARD_REDUCTIONS_EXCEED")
    res = await client.post(PATH, json=BODY)
    assert res.status_code == 422
    assert "4.14 a" in res.json()["error"]["message"]

  async def test_saves_the_year_in_the_callers_name_and_answers_201_for_a_new_one(
    self, client: httpx.AsyncClient, user: User, company: UUID, save: Any
  ) -> None:
    save.answer = OperationOutcome(ok=True, data=YEAR, created=True)
    assert (await client.post(PATH, json=BODY)).status_code == 201
    [(ctx, input_, dry_run)] = save.calls
    assert (ctx.company_id, ctx.user_id) == (company, user.id)
    assert (input_, dry_run) == (BODY, False)
    # Added in the port: a replaced year answers 200.
    save.answer = OperationOutcome(ok=True, data=YEAR, created=False)
    assert (await client.post(PATH, json=BODY)).status_code == 200

  async def test_answers_the_preview_on_a_dry_run(self, client: httpx.AsyncClient, company: UUID, save: Any) -> None:
    save.answer = OperationOutcome(ok=True, dry_run=True, preview={"carried_forward": 40_000})
    res = await client.post(f"{PATH}?dry_run=true", json=BODY)
    assert res.status_code == 200
    assert res.json()["data"] == {"carried_forward": 40_000}
    assert save.calls[0][2] is True


class TestOneYear:
  async def test_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{PATH}/tlc-1")).status_code == 401

  async def test_404_for_a_year_the_company_does_not_have(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, loss_carryforward, "get_loss_carryforward", refused("LOSS_CARRYFORWARD_NOT_FOUND"))
    assert (await client.get(f"{PATH}/nope")).status_code == 404

  async def test_answers_the_year(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answers(monkeypatch, loss_carryforward, "get_loss_carryforward", OperationOutcome(ok=True, data=YEAR))
    res = await client.get(f"{PATH}/tlc-1")
    assert (res.status_code, res.json()["data"]) == (200, YEAR)
    assert calls == [("tlc-1",)]


class TestProposal:
  async def test_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{PATH}/proposal?fiscal_period_id={PERIOD}")).status_code == 401

  async def test_400_without_a_fiscal_period_id(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answers(monkeypatch, closing, "propose_loss_carryforward")
    assert (await client.get(f"{PATH}/proposal")).status_code == 400
    assert (await client.get(f"{PATH}/proposal?fiscal_period_id=nope")).status_code == 400
    assert calls == []

  async def test_404_for_a_fiscal_period_the_company_does_not_have(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, closing, "propose_loss_carryforward", refused("FISCAL_PERIOD_NOT_FOUND"))
    assert (await client.get(f"{PATH}/proposal?fiscal_period_id={PERIOD}")).status_code == 404

  async def test_answers_the_candidates_and_writes_nothing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = answers(monkeypatch, loss_carryforward, "save_loss_carryforward")
    proposal = {"candidates": [{"source": "ink2_history", "amount": 180_000}], "result_before_deficit": 20_000}
    asked = answers(monkeypatch, closing, "propose_loss_carryforward", OperationOutcome(ok=True, data=proposal))
    res = await client.get(f"{PATH}/proposal?fiscal_period_id={PERIOD}")
    assert (res.status_code, res.json()["data"]) == (200, proposal)
    assert (asked, saved) == ([(PERIOD,)], [])
