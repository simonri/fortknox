"""Port of src/lib/salary/__tests__/list-runs.test.ts (9 cases): the salary-run list behind the v1 route
GET /salary-runs and the MCP tool gnubok_list_salary_runs. The filters, the oldest-first keyset order and the
next_cursor contract are what both doors rely on.

The TS asserted the mock's filter and order calls; here the runs are real rows and the same contract is asserted on
what comes back: another company's run is never listed, the order is (created_at, id) ascending, the page fetches one
row past the limit to decide next_cursor, and a cursor continues strictly after its row. The v1 cursor codec
(public_v1, lib/api/v1/pagination.ts) is a stub, faked with the TS behavior while it raises PortStub.
"""

import base64
import json
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.accounts.ops import sqlstate
from api.common.zod import safe_parse, zod_output
from api.models.user import User
from api.public_v1 import service as public_v1
from api.salary.list_runs import SalaryRunListFiltersSchema, list_salary_runs
from api.tests.documents.conftest import fake_while_stubbed
from api.tests.salary.conftest import insert_run, rename_table
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

_ISO = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})$"


def _encode(r: dict[str, Any] | None) -> str | None:
  return base64.urlsafe_b64encode(json.dumps({"ts": r["created_at"], "id": r["id"]}).encode()).decode().rstrip("=") if r else None


def _decode(cursor: str | None) -> dict[str, str] | None:
  if not cursor:
    return None
  try:
    parsed = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
  except ValueError:
    return None
  if not isinstance(parsed, dict) or not isinstance(parsed.get("ts"), str) or not isinstance(parsed.get("id"), str):
    return None
  if not re.match(_ISO, parsed["ts"]):
    return None
  return {"ts": parsed["ts"], "id": parsed["id"]}


@pytest.fixture(autouse=True)
def cursor_codec(monkeypatch: pytest.MonkeyPatch) -> None:
  """encodeDefaultCursor / decodeDefaultCursor (lib/api/v1/pagination.ts) while public_v1's stubs."""
  fake_while_stubbed(monkeypatch, public_v1, "encode_default_cursor", _encode)
  fake_while_stubbed(monkeypatch, public_v1, "decode_default_cursor", _decode)


async def _run(session: AsyncSession, company: UUID, user: User, n: int, **values: Any) -> UUID:
  """run(n) of the TS fixture: a booked run for 2026-0n, created 2026-0n-01 08:00 UTC."""
  return await insert_run(
    session,
    company,
    user.id,
    period_month=n,
    status=values.pop("status", "booked"),
    voucher_series="L",
    total_gross=35000,
    total_tax=8200,
    total_net=26800,
    total_avgifter=10997,
    total_employer_cost=45997,
    created_at=datetime(2026, n, 1, 8, 0, tzinfo=UTC),
    **values,
  )


def _ids(result: dict[str, Any]) -> list[str]:
  return [r["id"] for r in result["data"]["runs"]]


@pytest.mark.asyncio
class TestListSalaryRuns:
  async def test_scopes_to_the_company_orders_oldest_first_and_fetches_one_row_past_the_page(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    second = await _run(session, company, user, 2)
    first = await _run(session, company, user, 1)
    other_company = await make_company(session, user)
    await _run(session, other_company, user, 1)

    result = await list_salary_runs(session, company, limit=10)

    assert result["ok"] is True
    assert _ids(result) == [str(first), str(second)]
    assert result["data"]["next_cursor"] is None
    one = result["data"]["runs"][0]
    assert list(one) == [c.strip() for c in "id, period_year, period_month, payment_date, deviation_period_start, deviation_period_end, status, voucher_series, total_gross, total_tax, total_net, total_avgifter, total_employer_cost, agi_generated_at, agi_submitted_at, approved_at, paid_at, booked_at, created_at".split(",")]
    assert one["period_year"] == 2026 and one["period_month"] == 1 and one["payment_date"] == "2026-01-25"
    assert one["status"] == "booked" and one["voucher_series"] == "L"
    assert one["total_gross"] == 35000 and one["total_employer_cost"] == 45997
    # Exactly one past the page decides next_cursor: a page of 2 over 2 rows is the last page.
    assert (await list_salary_runs(session, company, limit=2))["data"]["next_cursor"] is None
    assert (await list_salary_runs(session, company, limit=1))["data"]["next_cursor"] is not None

  async def test_applies_the_year_month_and_status_filters(self, session: AsyncSession, user: User, company: UUID) -> None:
    match = await _run(session, company, user, 9, status="draft")
    await _run(session, company, user, 8, status="draft")
    await _run(session, company, user, 7)
    await insert_run(session, company, user.id, period_year=2025, period_month=9, status="draft")

    result = await list_salary_runs(session, company, period_year=2026, period_month=9, status="draft")

    assert _ids(result) == [str(match)]

  async def test_defaults_to_a_page_of_50(self, session: AsyncSession, user: User, company: UUID) -> None:
    for year in range(2020, 2025):
      for month in range(1, 13):
        await insert_run(session, company, user.id, period_year=year, period_month=month)
    full = await list_salary_runs(session, company)
    assert len(full["data"]["runs"]) == 50
    assert full["data"]["next_cursor"] == _encode(full["data"]["runs"][-1])

  async def test_trims_to_the_page_and_points_next_cursor_at_its_last_row_when_more_remain(self, session: AsyncSession, user: User, company: UUID) -> None:
    ids = [await _run(session, company, user, n) for n in (1, 2, 3)]

    result = await list_salary_runs(session, company, limit=2)

    assert result["ok"] is True
    assert _ids(result) == [str(ids[0]), str(ids[1])]
    assert result["data"]["next_cursor"] == _encode(result["data"]["runs"][1])

  async def test_continues_after_the_cursor_with_a_strict_keyset_predicate(self, session: AsyncSession, user: User, company: UUID) -> None:
    ids = [await _run(session, company, user, n) for n in (1, 2, 3)]
    # A run with the cursor row's created_at but a larger id comes after it; a smaller id does not.
    twin_ts = datetime(2026, 2, 1, 8, 0, tzinfo=UTC)
    twins = [await insert_run(session, company, user.id, period_month=m, created_at=twin_ts) for m in (10, 11)]
    page = await list_salary_runs(session, company, limit=10)
    second_ts_rows = [r for r in page["data"]["runs"] if r["created_at"] == page["data"]["runs"][1]["created_at"]]
    assert {r["id"] for r in second_ts_rows} == {str(ids[1]), *map(str, twins)}

    cursor_row = second_ts_rows[1]
    result = await list_salary_runs(session, company, cursor=_encode(cursor_row), limit=10)

    expected = [r["id"] for r in second_ts_rows[2:]] + [str(ids[2])]
    assert _ids(result) == expected

  async def test_starts_from_the_first_page_when_the_cursor_does_not_decode(self, session: AsyncSession, user: User, company: UUID) -> None:
    ids = [await _run(session, company, user, n) for n in (1, 2)]
    result = await list_salary_runs(session, company, cursor="not-a-cursor")
    assert _ids(result) == [str(i) for i in ids]

  async def test_hands_a_database_error_to_the_door(self, session: AsyncSession, user: User, company: UUID) -> None:
    await rename_table(session, "salary_runs")

    result = await list_salary_runs(session, company)

    assert result["ok"] is False and result["code"] == "UNKNOWN_ERROR"
    assert sqlstate(result["error"]) == "42P01"


class TestSalaryRunListFiltersSchema:
  def test_coerces_a_query_string_year_and_accepts_every_status(self) -> None:
    parsed = safe_parse(SalaryRunListFiltersSchema, {"period_year": "2026", "status": "corrected"})
    assert parsed.success
    assert zod_output(parsed.data) == {"period_year": 2026, "status": "corrected"}
    for status in ("draft", "review", "approved", "paid", "booked", "corrected"):
      assert safe_parse(SalaryRunListFiltersSchema, {"status": status}).success

  def test_refuses_a_year_out_of_range_and_an_unknown_status(self) -> None:
    assert safe_parse(SalaryRunListFiltersSchema, {"period_year": 1999}).success is False
    assert safe_parse(SalaryRunListFiltersSchema, {"status": "cancelled"}).success is False
