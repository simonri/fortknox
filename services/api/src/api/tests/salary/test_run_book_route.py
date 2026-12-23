"""Port of src/app/api/salary/runs/[id]/book/__tests__/route.test.ts (7 cases), plus the posting itself.

The TS queued the run, the roster, the claim RPC and the status flip, and mocked createSalaryRunEntries (the call
args were the contract). Here the run and roster are rows, the claim is the real conditional UPDATE, and the same
cases replace create_salary_run_entries at book_run's import site. The extra cases post for real: the vouchers are
exactly build_salary_run_entry_lines, and a re-book adopts what is already posted."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import structlog
from api.models.user import User
from api.salary import book_run
from api.salary.salary_entries import SalaryRunPartiallyBookedError, build_salary_run_entry_lines, salary_run_data_from_rows, salary_run_description
from api.tests.ledger.conftest import insert_period
from api.tests.salary.conftest import (
  anonymous,
  count,
  insert_employee,
  insert_line_item,
  insert_row,
  insert_run,
  insert_run_employee,
  journal_entry_ids,
  row,
  salary_entry,
)
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/runs/{}/book"
TOTALS = {"total_gross": 30000, "total_tax": 7000, "total_net": 23000, "total_avgifter": 9426}
ROSTER = {
  "gross_salary": 30000,
  "tax_withheld": 7000,
  "net_salary": 23000,
  "avgifter_amount": 9426,
  "avgifter_basis": 30000,
  "avgifter_rate": Decimal("0.3142"),
  "avgifter_category": "standard",
  "vacation_accrual": 0,
  "vacation_accrual_avgifter": 0,
}


async def paid_run(session: AsyncSession, user: User, company: UUID, **values: Any) -> UUID:
  return await insert_run(session, company, user.id, period_month=4, status="paid", voucher_series="A", **values)


class TestNollkorning:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await paid_run(session, user, company)
    assert (await anonymous(app, "POST", URL.format(run_id))).status_code == 401

  async def test_books_an_empty_roster_zero_total_run_without_creating_journal_entries(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, posting: dict[str, Any], emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await paid_run(session, user, company)
    res = await client.post(URL.format(run_id))
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "booked"
    assert posting["calls"] == []
    assert [e["type"] for e in emitted] == ["salary_run.booked"]
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["booking_claim_id"], stored["salary_entry_id"]) == ("booked", None, None)

  async def test_books_a_run_whose_employees_were_all_set_to_0_kr_as_a_nollkorning(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, posting: dict[str, Any]
  ) -> None:
    run_id = await paid_run(session, user, company)
    await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id), gross_salary=0)
    res = await client.post(URL.format(run_id))
    assert res.status_code == 200
    assert posting["calls"] == []

  async def test_passes_each_employee_default_dimensions_bag_from_the_join_to_the_engine(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, posting: dict[str, Any]
  ) -> None:
    je1, je2 = await journal_entry_ids(session, user, company, 2)
    posting["result"] = {"salaryEntry": {"id": je1}, "avgifterEntry": {"id": je2}, "vacationEntry": None, "pensionEntry": None}
    run_id = await paid_run(session, user, company, **TOTALS)
    eid = await insert_employee(session, company, user.id, default_dimensions='{"1": "KS01"}')
    await insert_run_employee(session, company, run_id, eid, **ROSTER)
    res = await client.post(URL.format(run_id))
    assert res.status_code == 200
    assert len(posting["calls"]) == 1
    assert posting["calls"][0]["employees"][0]["default_dimensions"] == {"1": "KS01"}
    stored = await row(session, "salary_runs", run_id)
    assert (str(stored["salary_entry_id"]), str(stored["avgifter_entry_id"]), stored["status"]) == (je1, je2, "booked")


class TestPostedVouchersThatDoNotMatch:
  async def test_answers_409_naming_the_vouchers_to_reverse_and_leaves_the_run_unbooked(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, posting: dict[str, Any], emitted: list[dict[str, Any]]
  ) -> None:
    posting["error"] = SalaryRunPartiallyBookedError(
      [{"id": "je-7", "voucher_series": "L", "voucher_number": 7}, {"id": "je-9", "voucher_series": "L", "voucher_number": 9}]
    )
    run_id = await paid_run(session, user, company, **TOTALS)
    await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id), **ROSTER)
    res = await client.post(URL.format(run_id))
    assert res.status_code == 409
    body = res.json()
    assert body["error"]["code"] == "SALARY_RUN_PARTIALLY_BOOKED"
    # The user reads which vouchers to reverse, not a generic failure.
    assert "(L7, L9)" in body["error"]["message"]
    assert body["error"]["details"] == {"voucher_numbers": ["L7", "L9"], "entry_ids": ["je-7", "je-9"]}
    assert "salary_run.booked" not in [e["type"] for e in emitted]
    stored = await row(session, "salary_runs", run_id)
    # Unbooked, and the claim handed back so a retry can start at once.
    assert (stored["status"], stored["booking_claim_id"]) == ("paid", None)


class TestConcurrentBooking:
  """accounted#3251: the second call loses the database claim and is told the run is being booked."""

  async def test_answers_409_salary_run_booking_in_progress_in_swedish_and_posts_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, posting: dict[str, Any], emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await paid_run(session, user, company, **TOTALS)
    await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id))
    # Another call holds the run: a live claim.
    await session.execute(
      text("UPDATE salary_runs SET booking_claim_id = gen_random_uuid(), booking_claimed_at = clock_timestamp() WHERE id = :r"), {"r": run_id}
    )
    res = await client.post(URL.format(run_id))
    assert res.status_code == 409
    body = res.json()
    assert body["error"]["code"] == "SALARY_RUN_BOOKING_IN_PROGRESS"
    assert "håller redan på att bokföras" in body["error"]["message"]
    assert posting["calls"] == []
    assert emitted == []

  async def test_takes_over_a_stale_claim(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, posting: dict[str, Any]) -> None:
    run_id = await paid_run(session, user, company)
    await session.execute(
      text("UPDATE salary_runs SET booking_claim_id = gen_random_uuid(), booking_claimed_at = clock_timestamp() - interval '16 minutes' WHERE id = :r"),
      {"r": run_id},
    )
    assert (await client.post(URL.format(run_id))).status_code == 200


class TestPaymentDateAhead:
  """crm#1216: booking dates the vouchers on a payout that has not happened."""

  async def test_answers_422_in_swedish_without_the_confirmation_and_posts_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, posting: dict[str, Any]
  ) -> None:
    run_id = await paid_run(session, user, company, payment_date="2999-12-31", **TOTALS)
    for body in (None, {"confirm_payment_date_ahead": "yes"}):
      res = await client.post(URL.format(run_id), json=body)
      assert res.status_code == 422
      error = res.json()["error"]
      assert error["code"] == "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED"
      assert "utbetalningsdag har inte kommit än" in error["message"]
      assert error["details"]["payment_date"] == "2999-12-31"
    assert posting["calls"] == []
    assert (await row(session, "salary_runs", run_id))["status"] == "paid"

  async def test_books_when_the_request_confirms_the_payment_date(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, posting: dict[str, Any]
  ) -> None:
    je1, je2 = await journal_entry_ids(session, user, company, 2)
    posting["result"] = {"salaryEntry": {"id": je1}, "avgifterEntry": {"id": je2}, "vacationEntry": None, "pensionEntry": None}
    run_id = await paid_run(session, user, company, payment_date="2999-12-31", **TOTALS)
    await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id), **ROSTER)
    res = await client.post(URL.format(run_id), json={"confirm_payment_date_ahead": True})
    assert (res.status_code, res.json()["data"]["status"]) == (200, "booked")
    assert len(posting["calls"]) == 1


class TestRefusals:
  async def test_answers_400_for_a_run_that_is_not_paid(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, status="approved")
    res = await client.post(URL.format(run_id))
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]) == ("SALARY_RUN_BOOK_NOT_PAID", {"current_status": "approved"})


async def _booked_lines(session: AsyncSession, company: UUID, run_id: UUID) -> list[list[tuple[str, Decimal, Decimal]]]:
  entries = (
    await session.execute(
      text(
        "SELECT id FROM journal_entries WHERE company_id = :c AND source_type = 'salary_payment' AND source_id = :r AND status = 'posted' "
        + "ORDER BY voucher_number"
      ),
      {"c": company, "r": run_id},
    )
  ).scalars()
  out = []
  for entry_id in list(entries):
    lines = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY account_number, debit_amount"),
        {"e": entry_id},
      )
    ).all()
    out.append([(a, Decimal(d), Decimal(c)) for a, d, c in lines])
  return out


def _expected(lines: list[dict[str, Any]]) -> list[tuple[str, Decimal, Decimal]]:
  return sorted(((li["account_number"], Decimal(str(li["debit_amount"])), Decimal(str(li["credit_amount"]))) for li in lines), key=lambda t: (t[0], t[1]))


class TestPosting:
  async def _run(self, session: AsyncSession, user: User, company: UUID) -> tuple[UUID, UUID]:
    await insert_period(session, company, user.id)
    run_id = await paid_run(
      session,
      user,
      company,
      total_gross=30000.99,
      total_tax=7000,
      total_net=23000.99,
      total_avgifter=Decimal("9426.31"),
      total_vacation_accrual=Decimal("3600.12"),
    )
    await session.execute(
      text("UPDATE salary_runs SET calculation_params = CAST(:p AS jsonb) WHERE id = :r"), {"p": '{"slpRate": 0.2426, "avgifterTotal": 0.3142}', "r": run_id}
    )
    eid = await insert_employee(session, company, user.id)
    sre = await insert_run_employee(
      session,
      company,
      run_id,
      eid,
      **{
        **ROSTER,
        "gross_salary": Decimal("30000.99"),
        "net_salary": Decimal("23000.99"),
        "avgifter_amount": Decimal("9426.31"),
        "avgifter_basis": Decimal("30000.99"),
        "vacation_accrual": Decimal("3600.12"),
        "vacation_accrual_avgifter": Decimal("1131.16"),
      },
    )
    return run_id, sre

  async def test_posts_exactly_the_preview_builders_vouchers_and_links_them(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, emitted: list[dict[str, Any]]
  ) -> None:
    run_id, _ = await self._run(session, user, company)
    run = dict((await session.execute(text("SELECT * FROM salary_runs WHERE id = :r"), {"r": run_id})).mappings().one())
    roster = [
      {
        **ROSTER,
        "employee_id": "e",
        "gross_salary": 30000.99,
        "net_salary": 23000.99,
        "avgifter_amount": 9426.31,
        "avgifter_basis": 30000.99,
        "avgifter_rate": 0.3142,
        "vacation_accrual": 3600.12,
        "vacation_accrual_avgifter": 1131.16,
        "employee": {},
        "line_items": [],
      }
    ]
    built = build_salary_run_entry_lines(
      salary_run_data_from_rows({**run, "calculation_params": {"slpRate": 0.2426}}, roster), salary_run_description(run), "1930"
    )

    res = await client.post(URL.format(run_id))
    assert res.status_code == 200, res.text
    posted = await _booked_lines(session, company, run_id)
    assert posted == [_expected(built["salaryLines"]), _expected(built["avgifterLines"]), _expected(built["vacationLines"])]
    # The whole-krona 2731 and the 3740 utjämning: trunc(30 000 x 0,3142) = 9 426.
    assert ("2731", Decimal("0"), Decimal("9426.00")) in posted[1]
    assert ("3740", Decimal("0"), Decimal("0.31")) in posted[1]
    stored = await row(session, "salary_runs", run_id)
    assert stored["status"] == "booked"
    assert stored["booking_claim_id"] is None
    assert stored["salary_entry_id"] is not None and stored["avgifter_entry_id"] is not None and stored["vacation_entry_id"] is not None
    assert stored["pension_entry_id"] is None
    booked = [e for e in emitted if e["type"] == "salary_run.booked"]
    assert len(booked) == 1 and len(booked[0]["payload"]["entryIds"]) == 3
    # The missing salary accounts were created from the BAS reference.
    assert (
      await count(
        session, "SELECT count(*) FROM chart_of_accounts WHERE company_id = :c AND account_number IN ('7210', '2710', '2731', '3740', '2920')", c=company
      )
      == 5
    )

  async def test_a_retry_after_an_interrupted_posting_adopts_the_posted_vouchers(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id, _ = await self._run(session, user, company)
    assert (await client.post(URL.format(run_id))).status_code == 200
    first = await row(session, "salary_runs", run_id)
    # The flip never happened: the run is paid again with its vouchers in the ledger.
    await session.execute(
      text("UPDATE salary_runs SET status = 'paid', salary_entry_id = NULL, avgifter_entry_id = NULL, vacation_entry_id = NULL WHERE id = :r"), {"r": run_id}
    )
    assert (await client.post(URL.format(run_id))).status_code == 200
    again = await row(session, "salary_runs", run_id)
    assert (again["salary_entry_id"], again["avgifter_entry_id"], again["vacation_entry_id"]) == (
      first["salary_entry_id"],
      first["avgifter_entry_id"],
      first["vacation_entry_id"],
    )
    assert await count(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_id = :r", c=company, r=run_id) == 3

  async def test_a_posted_voucher_that_matches_nothing_stops_the_booking(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:

    run_id, _ = await self._run(session, user, company)
    stray = await salary_entry(
      session, company, user.id, run_id, [("7210", 1, 0), ("1930", 0, 1)], voucher_series="L", voucher_number=7, entry_date="2026-04-25"
    )
    res = await client.post(URL.format(run_id))
    assert res.status_code == 409
    assert res.json()["error"]["details"] == {"voucher_numbers": ["L7"], "entry_ids": [str(stray)]}
    assert (await row(session, "salary_runs", run_id))["status"] == "paid"


class TestPostingEdges:
  async def test_answers_500_without_an_open_fiscal_period_and_hands_the_claim_back(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await paid_run(session, user, company, **TOTALS)
    await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id), **ROSTER)
    res = await client.post(URL.format(run_id))
    assert res.status_code == 500
    body = res.json()["error"]
    assert body["code"] == "SALARY_RUN_BOOK_FAILED"
    assert "Ingen öppen räkenskapsperiod" in body["details"]["reason"]
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["booking_claim_id"]) == ("paid", None)

  async def test_books_an_utlagg_repayment_while_the_claim_settle_is_not_ported(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # purchasing's settle_expense_claims_via_salary_run is a stub: the TS's failed RPC is logged and the booking
    # stands (the claim stays open until purchasing lands).
    await insert_period(session, company, user.id)
    run_id = await paid_run(session, user, company, total_net=Decimal("250.50"))
    eid = await insert_employee(session, company, user.id)
    sre = await insert_run_employee(session, company, run_id, eid, gross_salary=0, net_salary=Decimal("250.50"))
    claim = await insert_row(
      session,
      "expense_claims",
      {
        "company_id": company,
        "user_id": user.id,
        "employee_id": eid,
        "claimant_name": "Anna Andersson",
        "description": "Kabel",
        "expense_date": date(2026, 4, 1),
        "amount_sek": Decimal("250.50"),
        "expense_account": "5410",
        "liability_account": "2820",
      },
    )
    await insert_line_item(
      session, company, sre, item_type="expense_reimbursement", amount=Decimal("250.50"), account_number="2820", source_expense_claim_id=claim
    )
    res = await client.post(URL.format(run_id))
    assert res.status_code == 200, res.text
    assert (await row(session, "salary_runs", run_id))["status"] == "booked"
    assert await _booked_lines(session, company, run_id) == [[("1930", Decimal("0"), Decimal("250.50")), ("2820", Decimal("250.50"), Decimal("0"))]]


class TestAdvanceAndBook:
  """The book_salary_run pending-operation executor path (MCP gnubok_book_salary_run)."""

  async def test_walks_a_calculated_draft_run_to_booked_with_the_warnings(
    self, session: AsyncSession, user: User, company: UUID, emitted: list[dict[str, Any]]
  ) -> None:
    await insert_period(session, company, user.id)
    run_id = await insert_run(session, company, user.id, period_month=4, status="draft", voucher_series="A", calculation_params="{}", **TOTALS)
    eid = await insert_employee(session, company, user.id, f_skatt_status="not_verified")
    await insert_run_employee(session, company, run_id, eid, **ROSTER, calculation_breakdown='{"steps": []}')
    result = await book_run.advance_and_book_salary_run(session, company_id=company, user_id=user.id, salary_run_id=str(run_id), log=structlog.get_logger())
    assert result["ok"] is True, result
    warnings = result["data"]["warnings"]
    assert "Anna Andersson: F-skatt ej verifierad: 30% skatteavdrag och fulla avgifter tillämpas (f-skatt.md)" in warnings
    assert "Anna Andersson: E-post saknas, lönebesked kan inte skickas" in warnings
    assert [e["type"] for e in emitted if e["type"].startswith("salary_run.")] == ["salary_run.approved", "salary_run.booked"]
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["approved_by"]) == ("booked", user.id)
    assert stored["paid_at"] is not None and stored["salary_entry_id"] is not None

  async def test_refuses_a_roster_row_without_a_calculation(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id, period_month=4, status="review", **TOTALS)
    await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id), **ROSTER)
    result = await book_run.advance_and_book_salary_run(session, company_id=company, user_id=user.id, salary_run_id=str(run_id), log=structlog.get_logger())
    assert (result["ok"], result["code"], result["details"]) == (False, "SALARY_RUN_NOT_CALCULATED", {"employees": ["Anna Andersson"]})
    assert (await row(session, "salary_runs", run_id))["status"] == "review"
