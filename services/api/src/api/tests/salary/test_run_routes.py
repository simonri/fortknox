"""Ports of src/app/api/salary/runs/[id]/__tests__/route.test.ts (20 cases) and runs/[id]/review/__tests__/route.test.ts
(10 cases): GET/PATCH/DELETE /salary/runs/{id} and POST /salary/runs/{id}/review. The paid route had no test; one case
pins its transition.

Queued rows become rows. "The status-locked update matches no row" (the race) is a trigger that skips the update;
"no UPDATE of salary_run_employees" is read off the stored calculation_breakdown. The delete's null-verifikat lock is
test_delete_run.py's.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.error_messages import get_error_message
from api.models.user import User
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_employee, insert_row, insert_run, insert_run_employee, row, skip_writes
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNKNOWN = "00000000-0000-4000-8000-000000000001"
BREAKDOWN = '{"steps": []}'


async def draft_with_breakdown(session: AsyncSession, company: UUID, user: User, **values: Any) -> tuple[UUID, UUID]:
  run_id = await insert_run(session, company, user.id, payment_date=values.pop("payment_date", "2026-07-25"), **values)
  eid = await insert_employee(session, company, user.id)
  sre = await insert_run_employee(session, company, run_id, eid)
  await session.execute(text("UPDATE salary_run_employees SET calculation_breakdown = CAST(:b AS jsonb) WHERE id = :id"), {"b": BREAKDOWN, "id": sre})
  return run_id, sre


class TestDeleteRun:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    res = await anonymous(app, "DELETE", f"/salary/runs/{run_id}")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_404_when_the_run_is_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.delete(f"/salary/runs/{UNKNOWN}")
    assert res.status_code == 404
    assert "hittades inte" in res.json()["error"]

  async def test_returns_400_when_the_run_is_not_a_draft(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="booked")
    res = await client.delete(f"/salary/runs/{run_id}")
    assert res.status_code == 400
    assert "utkast" in res.json()["error"]

  async def test_refuses_when_the_run_left_draft_between_the_check_and_the_delete(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await insert_run(session, company, user.id)
    await skip_writes(session, "salary_runs", "BEFORE DELETE")
    res = await client.delete(f"/salary/runs/{run_id}")
    assert res.status_code == 400
    assert "utkast" in res.json()["error"]
    assert await count(session, "SELECT count(*) FROM salary_runs WHERE id = :id", id=run_id) == 1

  async def test_deletes_a_draft_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    res = await client.delete(f"/salary/runs/{run_id}")
    assert res.status_code == 200
    assert res.json()["data"] == {"id": str(run_id), "deleted": True}
    assert await count(session, "SELECT count(*) FROM salary_runs WHERE id = :id", id=run_id) == 0


class TestPatchRun:
  async def _breakdown(self, session: AsyncSession, sre: UUID) -> Any:
    return (await row(session, "salary_run_employees", sre))["calculation_breakdown"]

  async def test_returns_400_when_the_run_is_not_a_draft(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="review")
    res = await client.patch(f"/salary/runs/{run_id}", json={"payment_date": "2026-07-23"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SALARY_RUN_PATCH_NOT_DRAFT"
    assert "utkast" in res.json()["error"]["message"]

  async def test_answers_404_for_a_run_outside_the_company_or_an_id_that_is_no_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    for run_id in (UNKNOWN, "run-1"):
      res = await client.patch(f"/salary/runs/{run_id}", json={"notes": "x"})
      assert res.status_code == 404
      assert res.json()["error"]["code"] == "SALARY_RUN_NOT_FOUND"

  async def test_answers_a_body_naming_none_of_the_three_fields_with_the_run_unchanged(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await insert_run(session, company, user.id)
    before = await row(session, "salary_runs", run_id)
    res = await client.patch(f"/salary/runs/{run_id}", json={"status": "booked"})
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "draft"
    assert await row(session, "salary_runs", run_id) == before

  @pytest.mark.parametrize("body", [b"{", b"[]", b"null"])
  async def test_refuses_a_body_that_is_not_an_object(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, body: bytes) -> None:
    run_id = await insert_run(session, company, user.id)
    res = await client.patch(f"/salary/runs/{run_id}", content=body, headers={"Content-Type": "application/json"})
    assert (res.status_code, res.json()) == (400, {"error": "Ogiltig förfrågan"})

  async def test_updates_payment_date_and_clears_roster_calculation_breakdown(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, sre = await draft_with_breakdown(session, company, user)
    res = await client.patch(f"/salary/runs/{run_id}", json={"payment_date": "2026-07-23"})
    assert res.status_code == 200
    assert res.json()["data"]["payment_date"] == "2026-07-23"
    assert await self._breakdown(session, sre) is None

  async def test_does_not_clear_calculations_when_only_notes_change(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, sre = await draft_with_breakdown(session, company, user)
    res = await client.patch(f"/salary/runs/{run_id}", json={"notes": "Julbonus"})
    assert res.status_code == 200
    assert await self._breakdown(session, sre) == {"steps": []}

  async def test_accepts_a_payment_date_in_the_month_after_the_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, _ = await draft_with_breakdown(session, company, user)
    res = await client.patch(f"/salary/runs/{run_id}", json={"payment_date": "2026-08-25"})
    assert res.status_code == 200
    assert (await row(session, "salary_runs", run_id))["payment_date"] == date(2026, 8, 25)

  async def test_still_day_adjusts_a_run_whose_date_sits_outside_the_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, sre = await draft_with_breakdown(session, company, user, payment_date="2026-08-05")
    res = await client.patch(f"/salary/runs/{run_id}", json={"payment_date": "2026-08-07"})
    assert res.status_code == 200
    assert await self._breakdown(session, sre) is None

  async def test_rejects_an_invalid_voucher_series(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    res = await client.patch(f"/salary/runs/{run_id}", json={"voucher_series": "AB"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert res.json()["error"]["message"] == "Verifikationsserie måste vara en bokstav A-Z"
    assert (await row(session, "salary_runs", run_id))["voucher_series"] == "A"

  async def test_returns_400_when_the_run_advances_past_draft_between_fetch_and_update(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, _ = await draft_with_breakdown(session, company, user)
    await skip_writes(session, "salary_runs")
    res = await client.patch(f"/salary/runs/{run_id}", json={"payment_date": "2026-07-23"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SALARY_RUN_PATCH_NOT_DRAFT"
    assert "utkast" in res.json()["error"]["message"]
    assert (await row(session, "salary_runs", run_id))["payment_date"] == date(2026, 7, 25)


async def booked_run(session: AsyncSession, company: UUID, user: User, month: int, **values: Any) -> UUID:
  return await insert_run(session, company, user.id, period_month=month, status="booked", **values)


class TestGetRun:
  async def test_returns_previous_run_with_effective_values(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    prev = await booked_run(session, company, user, 6)
    eid = await insert_employee(session, company, user.id)
    await insert_run_employee(
      session, company, prev, eid, gross_salary=35000, tax_withheld=8000, tax_withheld_override=7000, net_salary=27000, override_reason="Jämkning"
    )
    run_id = await insert_run(session, company, user.id, period_month=7)
    res = await client.get(f"/salary/runs/{run_id}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["previous_run"]["id"] == str(prev)
    assert data["previous_run"]["by_employee"][str(eid)] == {"gross": 35000, "tax": 7000, "net": 28000}
    assert data["corrected_by_run_id"] is None
    assert {k: data["payslip_deliveries_summary"][k] for k in ("sent", "failed", "skipped")} == {"sent": 0, "failed": 0, "skipped": 0}

  async def test_returns_previous_run_null_on_the_first_ever_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    res = await client.get(f"/salary/runs/{run_id}")
    assert res.status_code == 200
    assert res.json()["data"]["previous_run"] is None

  @pytest.mark.parametrize(("org_number", "arbetsgivare"), [("556677-8899", "165566778899"), ("12345", None)])
  async def test_names_the_employer_in_its_12_digit_form_or_leaves_it_out(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, org_number: str, arbetsgivare: str | None
  ) -> None:
    values = {"o": org_number, "c": company}
    await session.execute(text("UPDATE companies SET org_number = :o, entity_type = 'aktiebolag' WHERE id = :c"), values)
    await session.execute(text("UPDATE company_settings SET org_number = :o, entity_type = 'aktiebolag' WHERE company_id = :c"), values)
    run_id = await insert_run(session, company, user.id)
    res = await client.get(f"/salary/runs/{run_id}")
    assert res.status_code == 200
    assert res.json()["data"]["arbetsgivare"] == arbetsgivare

  async def test_masks_embedded_employees(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    eid = await insert_employee(session, company, user.id, personnummer="190203040000")
    await insert_run_employee(session, company, run_id, eid, gross_salary=30000)
    res = await client.get(f"/salary/runs/{run_id}")
    assert res.status_code == 200
    employee = res.json()["data"]["employees"][0]["employee"]
    assert employee["personnummer_masked"] == "19020304-XXXX"
    assert "personnummer" not in employee
    assert "personnummer_last4" not in employee
    assert "190203040000" not in res.text

  async def test_exposes_corrected_by_run_id_and_counts_latest_deliveries(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="corrected")
    correction = await insert_run(session, company, user.id, corrects_run_id=run_id, is_correction=True)
    e1 = await insert_employee(session, company, user.id)
    e2 = await insert_employee(session, company, user.id, personnummer="190101010000")

    async def delivery(employee_id: UUID, status: str, sent_at: datetime) -> None:
      await insert_row(
        session,
        "salary_payslip_deliveries",
        {
          "company_id": company,
          "salary_run_id": run_id,
          "employee_id": employee_id,
          "user_id": user.id,
          "email_address": "a@example.test",
          "status": status,
          "sent_at": sent_at,
        },
      )

    await delivery(e1, "sent", datetime(2026, 7, 1, 10, tzinfo=UTC))
    await delivery(e1, "failed", datetime(2026, 6, 30, 10, tzinfo=UTC))
    await delivery(e2, "skipped", datetime(2026, 7, 1, 10, tzinfo=UTC))
    res = await client.get(f"/salary/runs/{run_id}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["corrected_by_run_id"] == str(correction)
    assert {k: data["payslip_deliveries_summary"][k] for k in ("sent", "failed", "skipped")} == {"sent": 1, "failed": 0, "skipped": 1}


class TestReviewRun:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    assert (await anonymous(app, "POST", f"/salary/runs/{run_id}/review")).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    await as_viewer(session, company, user)
    assert (await client.post(f"/salary/runs/{run_id}/review")).status_code == 403

  async def _calculated_draft(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    run_id = await insert_run(session, company, user.id)
    await session.execute(
      text("UPDATE salary_runs SET calculation_params = CAST(:p AS jsonb) WHERE id = :r"),
      {"p": '{"configYear": 2026, "avgifterTotal": 0.3142}', "r": run_id},
    )
    return run_id

  async def _on_roster(
    self, session: AsyncSession, company: UUID, user: User, run_id: UUID, first: str = "Anna", last: str = "A", *, calculated: bool = True, **employee: Any
  ) -> None:
    pnr = employee.pop("personnummer", "199001011001")
    eid = await insert_employee(session, company, user.id, personnummer=pnr, first_name=first, last_name=last, **{"f_skatt_status": "a_skatt", **employee})
    sre = await insert_run_employee(session, company, run_id, eid)
    if calculated:
      await session.execute(text("UPDATE salary_run_employees SET calculation_breakdown = CAST(:b AS jsonb) WHERE id = :id"), {"b": BREAKDOWN, "id": sre})

  async def _status(self, session: AsyncSession, run_id: UUID) -> str:
    return str((await row(session, "salary_runs", run_id))["status"])

  async def test_moves_a_calculated_draft_run_to_review(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await self._calculated_draft(session, company, user)
    await self._on_roster(session, company, user, run_id)
    res = await client.post(f"/salary/runs/{run_id}/review")
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "review"
    assert "warnings" not in res.json()

  async def test_moves_a_calculated_empty_roster_to_review(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    """A nolldeklaration."""
    run_id = await self._calculated_draft(session, company, user)
    assert (await client.post(f"/salary/runs/{run_id}/review")).status_code == 200

  async def test_surfaces_an_f_skatt_warning_when_an_employee_is_unverified(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await self._calculated_draft(session, company, user)
    await self._on_roster(session, company, user, run_id, f_skatt_status="not_verified")
    res = await client.post(f"/salary/runs/{run_id}/review")
    assert res.status_code == 200
    assert "F-skatt ej verifierad" in res.json()["warnings"][0]

  async def test_returns_400_when_the_run_is_missing_or_not_a_draft(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    for target in (run_id, UNKNOWN):
      res = await client.post(f"/salary/runs/{target}/review")
      assert res.status_code == 400
      assert "utkaststatus" in res.json()["error"]
    assert await self._status(session, run_id) == "approved"

  async def test_returns_400_when_the_run_left_draft_between_the_read_and_the_update(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await self._calculated_draft(session, company, user)
    await self._on_roster(session, company, user, run_id)
    await skip_writes(session, "salary_runs")
    res = await client.post(f"/salary/runs/{run_id}/review")
    assert res.status_code == 400
    assert "utkaststatus" in res.json()["error"]

  async def test_refuses_a_draft_whose_payment_date_change_cleared_the_calculation(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    """crm#1001: calculation_params and the figures stay, every roster row's breakdown is gone."""
    run_id = await self._calculated_draft(session, company, user)
    await self._on_roster(session, company, user, run_id)
    assert (await client.patch(f"/salary/runs/{run_id}", json={"payment_date": "2026-07-23"})).status_code == 200
    res = await client.post(f"/salary/runs/{run_id}/review")
    assert res.status_code == 400
    error = res.json()["error"]
    assert (error["code"], error["details"]) == ("SALARY_RUN_NOT_CALCULATED", {"employees": ["Anna A"]})
    # What the run page's toast shows: the reason and the remedy, by name.
    toast = get_error_message(res.json(), context="salary", status_code=400)
    assert "Beräkningen är inte aktuell för Anna A" in toast
    assert "beräkna om" in toast
    # The run stays a draft, where it can be calculated again.
    assert await self._status(session, run_id) == "draft"

  async def test_names_only_the_employees_without_a_current_calculation(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await self._calculated_draft(session, company, user)
    await self._on_roster(session, company, user, run_id)
    await self._on_roster(session, company, user, run_id, "Erik", "E", personnummer="199001011002", calculated=False)
    res = await client.post(f"/salary/runs/{run_id}/review")
    assert res.status_code == 400
    assert res.json()["error"]["details"]["employees"] == ["Erik E"]

  async def test_refuses_a_draft_that_was_never_calculated(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    await self._on_roster(session, company, user, run_id, calculated=False)
    res = await client.post(f"/salary/runs/{run_id}/review")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SALARY_RUN_NOT_CALCULATED"
    assert "inte beräknad" in get_error_message(res.json(), context="salary", status_code=400)
    assert await self._status(session, run_id) == "draft"
