"""Ports of the accrual plan route tests of bookkeeping.api.13:

- src/app/api/bookkeeping/accruals/[id]/__tests__/cancel-route.test.ts (6): "Ångra periodisering"
- src/app/api/bookkeeping/accruals/[id]/__tests__/route.test.ts (6): "Ändra periodisering"
- src/app/api/bookkeeping/accruals/__tests__/available-route.test.ts (4): what a new plan may spread

The TS mocked cancelManualSchedule, replanRemainingInstallments and readAccrualRoom under the routes. The cancel
operation is agent's (agent.api.17) and a stub here, so its `run` is replaced: the nearest boundary to the TS mock. The
last class pins the owner-value stubs (RULINGS ruling 1) to accrual-schedules.ts.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import service as operations
from api.bookkeeping import accruals_manual, accruals_service
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.zod import ZodValidationError, parse
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous
from fastapi import FastAPI

ENTRY_ID = "11111111-1111-4111-8111-111111111111"
SCHEDULE_ID = "22222222-2222-4222-8222-222222222222"
CANCEL = f"/bookkeeping/accruals/{SCHEDULE_ID}/cancel"
REPLAN = "/bookkeeping/accruals/sched-1"
AVAILABLE = "/bookkeeping/accruals/available"


def answer(monkeypatch: pytest.MonkeyPatch, target: Any, name: str, outcome: OperationOutcome) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
  calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

  async def fake(*args: Any, **kwargs: Any) -> OperationOutcome:
    calls.append((args, kwargs))
    return outcome

  monkeypatch.setattr(target, name, fake)
  return calls


def cancel_answers(monkeypatch: pytest.MonkeyPatch, outcome: OperationOutcome) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
  return answer(monkeypatch, operations.OperationStub, "run", outcome)


@pytest.mark.asyncio
class TestCancelRoute:
  async def test_returns_401_without_a_session(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = cancel_answers(monkeypatch, OperationOutcome(ok=True, data={}))
    assert (await anonymous(app, "POST", CANCEL, json={})).status_code == 401
    assert calls == []

  async def test_returns_400_for_an_invalid_body(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = cancel_answers(monkeypatch, OperationOutcome(ok=True, data={}))
    assert (await client.post(CANCEL, json={"dry_run": "yes"})).status_code == 400
    assert calls == []

  async def test_returns_404_for_an_unknown_or_malformed_schedule_id(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = cancel_answers(monkeypatch, OperationOutcome(ok=False, code="ACCRUAL_NOT_FOUND"))
    assert (await client.post(CANCEL, json={})).status_code == 404
    malformed = await client.post("/bookkeeping/accruals/not-a-uuid/cancel", json={})
    assert malformed.status_code == 404
    assert malformed.json()["error"]["code"] == "ACCRUAL_NOT_FOUND"
    assert len(calls) == 1

  async def test_refuses_an_invoice_plan_with_400(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    cancel_answers(monkeypatch, OperationOutcome(ok=False, code="ACCRUAL_CANCEL_NOT_MANUAL"))
    res = await client.post(CANCEL, json={})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ACCRUAL_CANCEL_NOT_MANUAL"

  async def test_previews_the_months_without_writing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = cancel_answers(monkeypatch, OperationOutcome(ok=True, dry_run=True, preview={"cancel_months": ["2026-09-01"], "reversed_amount": 2000}))
    res = await client.post(CANCEL, json={"dry_run": True})
    assert res.status_code == 200
    assert res.json()["data"]["reversed_amount"] == 2000
    args, kwargs = calls[0]
    assert args[0] is operations.ACCRUAL_SCHEDULES_CANCEL
    assert args[2] == {"accrual_schedule_id": SCHEDULE_ID}
    assert kwargs == {"dry_run": True}

  async def test_undoes_the_plan(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    data = {"accrual_schedule_id": SCHEDULE_ID, "status": "cancelled", "cancelled_months": 1, "reversed_entries": 2, "failed_reversals": 0}
    calls = cancel_answers(monkeypatch, OperationOutcome(ok=True, data=data))
    res = await client.post(CANCEL, json={})
    assert res.status_code == 200
    assert res.json() == {"data": data}
    args, kwargs = calls[0]
    assert (args[1].company_id, args[1].user_id) == (company, user.id)
    assert args[2] == {"accrual_schedule_id": SCHEDULE_ID}
    assert kwargs == {"dry_run": False}

  async def test_answers_the_warning_of_a_month_that_could_not_be_stornoed(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Not a TS case: the route passes the outcome's warnings on.
    warnings = [{"code": "ACCRUAL_REVERSAL_FAILED", "message": "En månad kunde inte makuleras."}]
    cancel_answers(monkeypatch, OperationOutcome(ok=True, data={"status": "active"}, warnings=warnings))
    assert (await client.post(CANCEL, json={})).json()["warnings"] == warnings


PREVIEW: dict[str, Any] = {
  "accrual_schedule_id": "sched-1",
  "period_start": "2026-01-01",
  "period_end_before": "2026-12-31",
  "period_end_after": "2026-12-31",
  "release_day_before": None,
  "release_day_after": 14,
  "remaining_amount": 11000,
  "before": [{"period_month": "2026-02-01", "amount": 1000, "booking_date": "2026-02-01"}],
  "after": [{"period_month": "2026-02-01", "amount": 1000, "booking_date": "2026-02-14"}],
}


def replan_answers(monkeypatch: pytest.MonkeyPatch, outcome: OperationOutcome) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
  return answer(monkeypatch, accruals_service, "replan_remaining_installments", outcome)


@pytest.mark.asyncio
class TestReplanRoute:
  async def test_answers_401_without_a_signed_in_user(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replan_answers(monkeypatch, OperationOutcome(ok=True, data=PREVIEW))
    assert (await anonymous(app, "PATCH", REPLAN, json={"release_day": 14})).status_code == 401
    assert calls == []

  async def test_answers_400_when_the_body_changes_nothing_or_names_an_impossible_day(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = replan_answers(monkeypatch, OperationOutcome(ok=True, data=PREVIEW))
    for body in ({}, {"release_day": 32}, {"period_end": "2026-13-01"}):
      assert (await client.patch(REPLAN, json=body)).status_code == 400
    assert calls == []

  async def test_answers_404_accrual_not_found_for_a_schedule_the_service_cannot_find(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replan_answers(monkeypatch, OperationOutcome(ok=False, code="ACCRUAL_NOT_FOUND"))
    res = await client.patch(REPLAN, json={"release_day": 14})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ACCRUAL_NOT_FOUND"

  async def test_answers_a_refusal_with_its_reason_and_the_swedish_message_naming_it(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replan_answers(
      monkeypatch,
      OperationOutcome(
        ok=False,
        code="ACCRUAL_REPLAN_INVALID",
        details={"reason": "nothing_pending"},
        message_sv="Alla månader är redan bokförda, så det finns inget kvar att planera om.",
      ),
    )
    res = await client.patch(REPLAN, json={"release_day": 14})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "ACCRUAL_REPLAN_INVALID"
    assert error["details"] == {"reason": "nothing_pending"}
    assert "redan bokförda" in error["message"]

  async def test_dry_run_answers_the_preview_and_passes_dry_run_to_the_service(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = replan_answers(monkeypatch, OperationOutcome(ok=True, dry_run=True, preview=PREVIEW))
    res = await client.patch(REPLAN, json={"release_day": 14, "dry_run": True})
    assert res.status_code == 200
    assert res.json()["data"] == PREVIEW
    (ctx, *rest), kwargs = calls[0]
    assert (ctx.company_id, ctx.user_id) == (company, user.id)
    assert rest == ["sched-1", {"release_day": 14}]
    assert kwargs == {"dry_run": True}

  async def test_commits_a_new_end_and_release_day_and_answers_the_result(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = replan_answers(monkeypatch, OperationOutcome(ok=True, data={**PREVIEW, "posted_now": 1}))
    res = await client.patch(REPLAN, json={"period_end": "2027-03-13", "release_day": None})
    assert res.status_code == 200
    assert res.json()["data"]["posted_now"] == 1
    assert calls[0][0][1:] == ("sched-1", {"period_end": "2027-03-13", "release_day": None})
    assert calls[0][1] == {"dry_run": False}


ROOM = {
  "balance_account": "1730",
  "direction": "expense",
  "deferral": True,
  "ledger_balance_sek": 6000,
  "planned_sek": 0,
  "origin_amount_sek": 12000,
  "available_sek": 6000,
}


@pytest.mark.asyncio
class TestAvailableRoute:
  async def test_returns_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{AVAILABLE}?direction=expense&balance_account=1730")).status_code == 401

  async def test_returns_400_for_an_account_outside_17xx_29xx(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answer(monkeypatch, accruals_manual, "read_accrual_room", OperationOutcome(ok=True, data=ROOM))
    res = await client.get(AVAILABLE, params={"direction": "expense", "balance_account": "1930"})
    assert res.status_code == 400
    assert "Balanskontot måste vara ett 17xx- eller 29xx-konto." in res.text
    assert calls == []

  async def test_returns_404_when_the_origin_verifikat_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    # The real read: no verifikat has the id.
    res = await client.get(AVAILABLE, params={"direction": "expense", "balance_account": "1730", "origin_journal_entry_id": ENTRY_ID})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ACCRUAL_ORIGIN_NOT_FOUND"

  async def test_answers_what_remains_on_the_account(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = answer(monkeypatch, accruals_manual, "read_accrual_room", OperationOutcome(ok=True, data=ROOM))
    query = {"direction": "expense", "balance_account": "1730", "origin_journal_entry_id": ENTRY_ID}
    res = await client.get(AVAILABLE, params=query)
    assert res.status_code == 200
    assert res.json()["data"] == ROOM
    assert calls[0][0][1:] == (company, query)


class TestReplanAccrualFieldsStub:
  """accrual-schedules.ts ReplanAccrualFields, replanChangesSomething and REPLAN_NEEDS_A_CHANGE, as agent's stubs."""

  def test_an_explicit_null_release_day_is_a_change_and_an_absent_one_is_not(self) -> None:
    assert operations.replan_changes_something(parse(operations.ReplanAccrualFields, {"release_day": None}))
    assert operations.replan_changes_something(parse(operations.ReplanAccrualFields, {"period_end": "2026-12-31"}))
    assert not operations.replan_changes_something(parse(operations.ReplanAccrualFields, {}))
    assert operations.REPLAN_NEEDS_A_CHANGE == {"message": "Ange ett nytt slutdatum, en ny bokföringsdag eller båda.", "path": ["period_end"]}

  @pytest.mark.parametrize("bad", [{"release_day": 0}, {"release_day": 32}, {"release_day": 1.5}, {"period_end": None}, {"period_end": "2026-02-30"}])
  def test_each_field_rule_refuses_what_the_ts_refuses(self, bad: dict[str, Any]) -> None:
    with pytest.raises(ZodValidationError):
      parse(operations.ReplanAccrualFields, bad)
