"""Port of src/app/api/bookkeeping/accruals/__tests__/create-route.test.ts (6): POST /bookkeeping/accruals, "Ny
periodisering".

The TS mocked createManualAccrualSchedule under the real accrualSchedulesCreate operation. The operation is agent's
(agent.api.17) and is a stub here (api.agent.service.ACCRUAL_SCHEDULES_CREATE), so these cases replace its `run`: the
nearest boundary to the TS mock. The created case's outcome is therefore what the operation answers after its
manualResult, already carrying accrual_schedule_id. The validation cases run the real body schema, and the last class
pins the owner-value stubs (RULINGS ruling 1) to accrual-schedules.ts.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import service as operations
from api.common.zod import ZodValidationError, parse
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI

ENTRY_ID = "11111111-1111-4111-8111-111111111111"
SCHEDULE_ID = "22222222-2222-4222-8222-222222222222"
INPUT: dict[str, Any] = {
  "direction": "expense",
  "amount_sek": 6000,
  "balance_account": "1730",
  "target_account": "6310",
  "period_start": "2026-07-01",
  "months": 6,
  "description": "Försäkring",
  "origin_journal_entry_id": ENTRY_ID,
}


def answer(monkeypatch: pytest.MonkeyPatch, outcome: dict[str, Any]) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []

  async def fake(self: Any, ctx: Any, input_: Any, *, dry_run: bool) -> Any:
    calls.append((ctx, input_, dry_run))
    return outcome

  monkeypatch.setattr(operations.OperationStub, "run", fake)
  return calls


@pytest.mark.asyncio
class TestCreateAccrualRoute:
  async def test_returns_401_without_a_session(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answer(monkeypatch, {"ok": True, "dryRun": True, "preview": {}})
    assert (await anonymous(app, "POST", "/bookkeeping/accruals", json=INPUT)).status_code == 401
    assert calls == []

  async def test_returns_400_without_months_or_period_end_and_for_a_target_outside_class_3_to_8(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = answer(monkeypatch, {"ok": True, "dryRun": True, "preview": {}})
    without_months = {k: v for k, v in INPUT.items() if k != "months"}
    assert (await client.post("/bookkeeping/accruals", json=without_months)).status_code == 400
    assert (await client.post("/bookkeeping/accruals", json={**INPUT, "target_account": "1930"})).status_code == 400
    assert calls == []

  async def test_returns_404_when_the_origin_verifikat_is_missing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answer(monkeypatch, {"ok": False, "code": "ACCRUAL_ORIGIN_NOT_FOUND"})
    res = await client.post("/bookkeeping/accruals", json=INPUT)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ACCRUAL_ORIGIN_NOT_FOUND"

  async def test_returns_400_with_what_remains_when_the_amount_exceeds_it(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answer(
      monkeypatch,
      {"ok": False, "code": "ACCRUAL_BALANCE_EXCEEDED", "details": {"available_sek": 6000}, "messageSv": "Det finns 6 000,00 kr kvar."},
    )
    res = await client.post("/bookkeeping/accruals", json={**INPUT, "amount_sek": 12000})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "ACCRUAL_BALANCE_EXCEEDED"
    assert error["details"] == {"available_sek": 6000}

  async def test_previews_the_installments_without_writing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answer(monkeypatch, {"ok": True, "dryRun": True, "preview": {"installments": [1, 2, 3, 4, 5, 6], "available_sek": 6000}})
    res = await client.post("/bookkeeping/accruals", json={**INPUT, "dry_run": True})
    assert res.status_code == 200
    assert len(res.json()["data"]["installments"]) == 6
    assert len(calls) == 1
    _, input_, dry_run = calls[0]
    assert {**input_, "amount_sek": float(input_["amount_sek"])} == INPUT
    assert dry_run is True

  async def test_creates_the_manual_plan(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    created = {
      "accrual_schedule_id": SCHEDULE_ID,
      "source_kind": "manual",
      "direction": "expense",
      "balance_account": "1730",
      "target_account": "6310",
      "total_amount": 6000,
      "period_start": "2026-07-01",
      "period_end": "2026-12-31",
      "months": 6,
      "origin_journal_entry_id": ENTRY_ID,
      "posting_floor_date": "2026-01-10",
    }
    calls = answer(monkeypatch, {"ok": True, "created": True, "data": created})
    res = await client.post("/bookkeeping/accruals", json=INPUT)
    assert res.status_code == 201
    assert res.json()["data"]["accrual_schedule_id"] == SCHEDULE_ID
    assert res.json()["data"]["period_end"] == "2026-12-31"
    ctx, input_, dry_run = calls[0]
    assert (ctx.company_id, ctx.user_id) == (company, user.id)
    assert {**input_, "amount_sek": float(input_["amount_sek"])} == INPUT
    assert dry_run is False


class TestCreateManualAccrualFieldsStub:
  """accrual-schedules.ts CreateManualAccrualFields, createNamesPeriod and CREATE_NEEDS_A_PERIOD, as agent's stubs."""

  def test_the_period_refine_and_its_message(self) -> None:
    assert operations.CREATE_NEEDS_A_PERIOD == {"message": "Ange antal månader eller ett slutdatum.", "path": ["months"]}
    without = parse(operations.CreateManualAccrualFields, {k: v for k, v in INPUT.items() if k != "months"})
    assert operations.create_names_period(without) is False
    assert operations.create_names_period(parse(operations.CreateManualAccrualFields, INPUT)) is True

  @pytest.mark.parametrize(
    ("change", "message"),
    [
      ({"balance_account": "1930"}, "Balanskontot måste vara ett 17xx- eller 29xx-konto."),
      ({"target_account": "1930"}, "Resultatkontot måste vara ett konto i klass 3-8."),
      ({"target_account": "9000"}, "Resultatkontot måste vara ett konto i klass 3-8."),
    ],
  )
  def test_refuses_accounts_outside_their_range(self, change: dict[str, str], message: str) -> None:
    with pytest.raises(ZodValidationError) as raised:
      parse(operations.CreateManualAccrualFields, {**INPUT, **change})
    assert message in [issue.message for issue in raised.value.issues]

  @pytest.mark.parametrize(
    "change",
    [{"amount_sek": 0}, {"amount_sek": 100000000}, {"months": 0}, {"months": 121}, {"months": 1.5}, {"description": "   "}, {"origin_journal_entry_id": "x"}],
  )
  def test_refuses_what_zod_refused(self, change: dict[str, Any]) -> None:
    with pytest.raises(ZodValidationError):
      parse(operations.CreateManualAccrualFields, {**INPUT, **change})

  def test_accepts_29xx_and_trims_the_description(self) -> None:
    parsed = parse(operations.CreateManualAccrualFields, {**INPUT, "balance_account": "2970", "target_account": "3010", "description": "  Hyra  "})
    assert parsed.description == "Hyra"
