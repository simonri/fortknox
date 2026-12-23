"""Port of src/app/api/salary/runs/[id]/preview/__tests__/route.test.ts (12 cases).

The TS queued the run, the roster and the journal_entries read; here they are rows (a booked run's vouchers are
real salary_payment entries of the run) and the real builder and bank-account resolver run."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.salary import salary_entries
from api.tests.salary.conftest import anonymous, insert_employee, insert_line_item, insert_run, insert_run_employee, rename_table, salary_entry
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/runs/{}/preview"
CALCULATION_PARAMS = '{"slpRate": 0.2426, "avgifterTotal": 0.3142}'
EMPLOYEE_ROW = {
  "gross_salary": 51158,
  "tax_withheld": 12268,
  "net_salary": 38890,
  "avgifter_amount": Decimal("16073.84"),
  "avgifter_basis": 51158,
  "avgifter_rate": Decimal("0.3142"),
  "avgifter_category": "standard",
  "vacation_accrual": 0,
  "vacation_accrual_avgifter": 0,
}


async def calculated_run(session: AsyncSession, user: User, company: UUID, *, status: str = "review", **values: Any) -> UUID:
  run_id = await insert_run(session, company, user.id, period_month=7, status=status, **values)
  await session.execute(text("UPDATE salary_runs SET calculation_params = CAST(:p AS jsonb) WHERE id = :r"), {"p": CALCULATION_PARAMS, "r": run_id})
  return run_id


async def roster(session: AsyncSession, user: User, company: UUID, run_id: UUID, *, f_skatt: bool = False, **values: Any) -> UUID:
  eid = await insert_employee(session, company, user.id, **({"f_skatt_status": "f_skatt"} if f_skatt else {}))
  return await insert_run_employee(session, company, run_id, eid, **{**EMPLOYEE_ROW, **values})


def find(lines: list[dict[str, Any]], account: str) -> dict[str, Any] | None:
  return next((li for li in lines if li["account_number"] == account), None)


def total(lines: list[dict[str, Any]], side: str) -> float:
  return round(sum(li[side] for li in lines) * 100) / 100


async def test_returns_401_when_not_authenticated(app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await calculated_run(session, user, company)
  assert (await anonymous(app, "GET", URL.format(run_id))).status_code == 401


async def test_returns_404_for_an_unknown_run(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.get(URL.format("00000000-0000-0000-0000-000000000001"))).status_code == 404


async def test_returns_an_empty_preview_for_a_run_without_employees(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await calculated_run(session, user, company)
  res = await client.get(URL.format(run_id))
  assert res.status_code == 200
  # The shape the page renders as "no vouchers are posted".
  assert res.json()["data"] == {"balanced": True, "salaryEntry": None, "avgifterEntry": None, "vacationEntry": None, "pensionEntry": None}


async def test_returns_500_not_an_empty_preview_when_the_roster_read_fails(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await calculated_run(session, user, company)
  await rename_table(session, "salary_line_items")
  res = await client.get(URL.format(run_id))
  assert res.status_code == 500
  assert res.json() == {"error": "Kunde inte läsa lönekörningens anställda"}


async def test_returns_500_when_the_posted_voucher_lookup_fails_for_a_booked_run(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
) -> None:
  run_id = await calculated_run(session, user, company, status="booked")
  await rename_table(session, "journal_entry_lines")
  # A failed lookup must not masquerade as "booked run with no vouchers".
  assert (await client.get(URL.format(run_id))).status_code == 500


async def test_previews_the_whole_krona_2731_3740_split_for_a_calculated_run(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
) -> None:
  run_id = await calculated_run(session, user, company)
  await roster(session, user, company, run_id)
  res = await client.get(URL.format(run_id))
  assert res.status_code == 200
  data = res.json()["data"]
  assert "booked" not in data
  lines = data["avgifterEntry"]["lines"]
  assert find(lines, "7510")["debit_amount"] == 16073.84
  assert find(lines, "2731")["credit_amount"] == 16073
  assert find(lines, "3740")["credit_amount"] == 0.84


async def test_returns_the_actual_posted_verifikat_for_a_booked_run(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await calculated_run(session, user, company, status="booked")
  salary = await salary_entry(
    session, company, user.id, run_id, [("7210", 51158, 0), ("2710", 0, 12268), ("1930", 0, 38890)], description="Lön 2026-07", voucher_number=214
  )
  # A pre-whole-krona legacy voucher: the view shows the posted öre-exact lines, never a projection with 3740.
  avgifter = await salary_entry(
    session,
    company,
    user.id,
    run_id,
    [("7510", Decimal("16073.84"), 0), ("2731", 0, Decimal("16073.84"))],
    description="Lön 2026-07: Arbetsgivaravgifter",
    voucher_number=215,
  )
  await session.execute(text("UPDATE salary_runs SET salary_entry_id = :s, avgifter_entry_id = :a WHERE id = :r"), {"s": salary, "a": avgifter, "r": run_id})
  res = await client.get(URL.format(run_id))
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["booked"] is True
  assert (data["salaryEntry"]["description"], data["salaryEntry"]["voucher"], data["salaryEntry"]["journal_entry_id"]) == ("Lön 2026-07", "A-214", str(salary))
  assert (data["avgifterEntry"]["description"], data["avgifterEntry"]["voucher"], data["avgifterEntry"]["journal_entry_id"]) == (
    "Lön 2026-07: Arbetsgivaravgifter",
    "A-215",
    str(avgifter),
  )
  assert find(data["avgifterEntry"]["lines"], "2731")["credit_amount"] == 16073.84
  assert find(data["avgifterEntry"]["lines"], "3740") is None
  assert data["vacationEntry"] is None
  assert data["pensionEntry"] is None


async def test_keeps_the_link_target_for_an_entry_that_has_no_voucher_number_yet(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  # journal_entries.voucher_number is NOT NULL in the schema, so the TS's queued null number is the read answering
  # one: the rows the lookup reads are handed over with the number blanked.
  from api.salary import posted_run_entries

  real = posted_run_entries.json_rows
  monkeypatch.setattr(posted_run_entries, "json_rows", lambda result: [{**r, "voucher_number": None} for r in real(result)])
  run_id = await calculated_run(session, user, company, status="booked")
  entry = await salary_entry(session, company, user.id, run_id, [("7210", 100, 0), ("1930", 0, 100)], description="Lön 2026-07")
  await session.execute(text("UPDATE salary_runs SET salary_entry_id = :e WHERE id = :r"), {"e": entry, "r": run_id})
  data = (await client.get(URL.format(run_id))).json()["data"]
  assert data["salaryEntry"]["voucher"] is None
  assert data["salaryEntry"]["journal_entry_id"] == str(entry)


class TestPreviewsTheBookingBuilder:
  """Feedback seq 384229: the preview IS the booking's line builder."""

  async def test_previews_a_bilforman_run_balanced(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await calculated_run(session, user, company)
    sre = await roster(session, user, company, run_id)
    await insert_line_item(session, company, sre, item_type="monthly_salary", amount=51158, account_number="7210")
    # The benefit raises the tax base but has no cash flow: no 7385 debit.
    await insert_line_item(session, company, sre, item_type="benefit_car", amount=7049, account_number="7385")
    res = await client.get(URL.format(run_id))
    assert res.status_code == 200
    data = res.json()["data"]
    lines = data["salaryEntry"]["lines"]
    assert find(lines, "7385") is None
    assert find(lines, "7210")["debit_amount"] == 51158
    assert find(lines, "2710")["credit_amount"] == 12268
    assert find(lines, "1930")["credit_amount"] == 38890
    assert total(lines, "debit_amount") == total(lines, "credit_amount")
    assert (data["salaryEntry"]["balanced"], data["salaryEntry"]["difference"]) == (True, 0)
    assert data["avgifterEntry"]["balanced"] is True
    assert data["balanced"] is True

  async def test_previews_the_net_pay_on_the_primary_bank_account(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    """Issue #3097: 1931, not 1930."""
    await session.execute(
      text("INSERT INTO cash_accounts (company_id, ledger_account, currency, is_primary, enabled, source) VALUES (:c, '1931', 'SEK', true, true, 'manual')"),
      {"c": company},
    )
    run_id = await calculated_run(session, user, company)
    await roster(session, user, company, run_id)
    data = (await client.get(URL.format(run_id))).json()["data"]
    lines = data["salaryEntry"]["lines"]
    assert find(lines, "1931")["credit_amount"] == 38890
    assert find(lines, "1930") is None
    assert data["salaryEntry"]["balanced"] is True

  async def test_applies_the_per_employee_tax_override_exactly_like_the_booking(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await calculated_run(session, user, company)
    await roster(session, user, company, run_id, tax_withheld_override=12000, override_reason="Jämkning")
    data = (await client.get(URL.format(run_id))).json()["data"]
    lines = data["salaryEntry"]["lines"]
    assert find(lines, "2710")["credit_amount"] == 12000
    assert find(lines, "1930")["credit_amount"] == 39158
    assert data["salaryEntry"]["balanced"] is True

  async def test_drops_the_zero_shaped_avgifter_entry_for_a_run_without_avgifter(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await calculated_run(session, user, company)
    await roster(session, user, company, run_id, f_skatt=True, avgifter_amount=0, avgifter_basis=0)
    data = (await client.get(URL.format(run_id))).json()["data"]
    assert data["avgifterEntry"] is None
    assert data["salaryEntry"]["balanced"] is True
    assert data["balanced"] is True


async def test_previews_the_remeasurement_for_a_run_calculated_under_remeasure(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Not in the TS test: the plan (salary.api.13) is faked, the route books its lines as the vacation voucher."""
  asked: list[Any] = []
  lines = [
    {"account_number": "7290", "debit_amount": Decimal("1200.50"), "credit_amount": Decimal(0)},
    {"account_number": "2920", "debit_amount": Decimal(0), "credit_amount": Decimal("1200.50")},
  ]

  async def plan(_session: Any, _company: Any, as_of: str, *, in_flight_run_id: str) -> dict[str, Any]:
    asked.append((as_of, in_flight_run_id))
    return {"ok": True, "data": {"lines": lines}}

  monkeypatch.setattr(salary_entries, "plan_vacation_liability_remeasure", plan)
  run_id = await calculated_run(session, user, company, payment_date="2026-07-24")
  await session.execute(
    text("UPDATE salary_runs SET calculation_params = calculation_params || CAST(:p AS jsonb) WHERE id = :r"),
    {"p": '{"salary_vacation_liability_method": "remeasure"}', "r": run_id},
  )
  # The accrual on the row is not what a remeasure run books.
  await roster(session, user, company, run_id, vacation_accrual=6000)
  data = (await client.get(URL.format(run_id))).json()["data"]
  assert asked == [("2026-07-24", str(run_id))]
  assert (data["vacationEntry"]["description"], data["vacationEntry"]["balanced"]) == ("Lön 2026-07: Semesterlöneskuld", True)
  assert [(li["account_number"], li["debit_amount"], li["credit_amount"]) for li in data["vacationEntry"]["lines"]] == [
    ("7290", 1200.5, 0),
    ("2920", 0, 1200.5),
  ]
  assert data["balanced"] is True
