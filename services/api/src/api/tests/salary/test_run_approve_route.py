"""Port of src/app/api/salary/runs/[id]/approve/__tests__/route.test.ts (8 cases): POST /salary/runs/{id}/approve,
the bank-detail guard.

The TS mocked refreshRunYtd and the event bus; here the run and its employees are rows, refresh_run_ytd runs for real
(the first case reads its result back from the roster) and the emitted event is captured from the real bus.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.events.bus import event_bus
from api.models.user import User
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  events: list[dict[str, Any]] = []
  original = event_bus.emit

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> Any:
    events.append({"type": evt.type, "payload": evt.payload.to_wire()})
    return await original(evt, *args, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


async def run_emp(
  session: AsyncSession,
  company: UUID,
  user: User,
  run_id: UUID,
  *,
  first_name: str,
  last_name: str,
  net_salary: float,
  tax_withheld: float = 0,
  clearing_number: str | None = None,
  bank_account_number: str | None = None,
  calculated: bool = True,
) -> UUID:
  eid = await insert_employee(
    session,
    company,
    user.id,
    first_name=first_name,
    last_name=last_name,
    clearing_number=clearing_number,
    bank_account_number=bank_account_number,
    email="employee@example.com",
  )
  extra: dict[str, Any] = {"calculation_breakdown": '{"steps": []}'} if calculated else {}
  return await insert_run_employee(
    session, company, run_id, eid, net_salary=net_salary, tax_withheld=tax_withheld, gross_salary=net_salary + tax_withheld, **extra
  )


async def review_run(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_run(session, company, user.id, status="review")


async def run_status(session: AsyncSession, run_id: UUID) -> str:
  return (await session.execute(text("SELECT status FROM salary_runs WHERE id = :r"), {"r": run_id})).scalar_one()


class TestApproveBankDetailGuard:
  async def test_approves_a_nollkorning_where_a_zero_net_employee_has_no_bank_details(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list
  ) -> None:
    run_id = await review_run(session, company, user)
    sre = await run_emp(session, company, user, run_id, first_name="Test", last_name="Testsson", net_salary=0)
    await run_emp(session, company, user, run_id, first_name="Anna", last_name="Exempelsson", net_salary=0)
    await session.execute(text("UPDATE salary_run_employees SET ytd_gross = 999 WHERE id = :s"), {"s": sre})

    res = await client.post(f"/salary/runs/{run_id}/approve")

    assert res.status_code == 200
    assert res.json()["data"]["status"] == "approved"
    # Approval brings the Ackumulerat snapshot up to date (refreshRunYtd for this run and company).
    ytd = (await session.execute(text("SELECT ytd_gross FROM salary_run_employees WHERE id = :s"), {"s": sre})).scalar_one()
    assert ytd == Decimal("0")
    assert [e["type"] for e in emitted] == ["salary_run.approved"]
    assert emitted[0]["payload"]["salaryRunId"] == str(run_id)

  async def test_still_blocks_when_an_employee_who_is_actually_paid_has_no_bank_details(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await review_run(session, company, user)
    await run_emp(session, company, user, run_id, first_name="Test", last_name="Testsson", net_salary=24000, tax_withheld=8000)

    res = await client.post(f"/salary/runs/{run_id}/approve")

    assert res.status_code == 400
    details = res.json()["details"]
    assert len(details) == 1
    assert "Test Testsson" in details[0]
    assert "Bankuppgifter saknas" in details[0]
    assert await run_status(session, run_id) == "review"

  async def test_blocks_overridably_by_name_when_stored_details_name_no_payable_account(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await review_run(session, company, user)
    await run_emp(
      session, company, user, run_id, first_name="Lena", last_name="Lund", net_salary=24000, clearing_number="5037", bank_account_number="96123456789"
    )

    res = await client.post(f"/salary/runs/{run_id}/approve")

    assert res.status_code == 400
    body = res.json()
    assert body["code"] == "SALARY_APPROVE_BANK_DETAILS_MISSING"
    assert body["overridable"] is True
    assert body["details"] == ["Lena Lund: kontonumret är ogiltigt (5-10 siffror, utan clearingnummer). Rätta bankuppgifterna."]
    assert "96123456789" not in res.text

  async def test_does_not_block_a_5_digit_clearing_with_a_10_digit_account(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await review_run(session, company, user)
    await run_emp(
      session, company, user, run_id, first_name="Sara", last_name="Svensson", net_salary=24000, clearing_number="8327-9", bank_account_number="9612345678"
    )
    assert (await client.post(f"/salary/runs/{run_id}/approve")).status_code == 200

  async def test_approves_a_mixed_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await review_run(session, company, user)
    await run_emp(
      session,
      company,
      user,
      run_id,
      first_name="Anna",
      last_name="Exempelsson",
      net_salary=24000,
      tax_withheld=8000,
      clearing_number="8327",
      bank_account_number="1234567",
    )
    await run_emp(session, company, user, run_id, first_name="Test", last_name="Testsson", net_salary=0)
    assert (await client.post(f"/salary/runs/{run_id}/approve")).status_code == 200

  async def test_flags_the_bank_detail_block_as_overridable(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await review_run(session, company, user)
    await run_emp(session, company, user, run_id, first_name="Test", last_name="Testsson", net_salary=24000, tax_withheld=8000)

    res = await client.post(f"/salary/runs/{run_id}/approve")

    assert res.status_code == 400
    assert (res.json()["code"], res.json()["overridable"]) == ("SALARY_APPROVE_BANK_DETAILS_MISSING", True)

  async def test_approves_past_missing_bank_details_with_force(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await review_run(session, company, user)
    await run_emp(session, company, user, run_id, first_name="Test", last_name="Testsson", net_salary=24000, tax_withheld=8000)

    res = await client.post(f"/salary/runs/{run_id}/approve", params={"force": "true"})

    assert res.status_code == 200
    body = res.json()
    assert body["data"]["status"] == "approved"
    assert any("Bankuppgifter saknas" in w for w in body["warnings"])

  async def test_force_does_not_bypass_a_missing_calculation(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await review_run(session, company, user)
    await run_emp(
      session,
      company,
      user,
      run_id,
      first_name="Test",
      last_name="Testsson",
      net_salary=24000,
      tax_withheld=8000,
      clearing_number="8327",
      bank_account_number="1234567",
      calculated=False,
    )

    res = await client.post(f"/salary/runs/{run_id}/approve", params={"force": "true"})

    assert res.status_code == 400
    body = res.json()
    assert (body["code"], body["overridable"]) == ("SALARY_APPROVE_BLOCKED", False)
    assert "Beräkning saknas" in body["details"][0]
    assert await run_status(session, run_id) == "review"
