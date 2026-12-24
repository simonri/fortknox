"""Port of src/lib/salary/__tests__/book-run.test.ts (46 cases): the shared salary-run booking orchestration (the
book route's core) and the advance-walk of the book_salary_run pending-operation executor (MCP
gnubok_book_salary_run).

The TS queued the run, the roster, the claim RPC and each update on a mock client, and mocked createSalaryRunEntries,
syncVacationLedgerForEmployees, refreshRunYtd and settleExpenseClaimsForBookedRun. Here the run, roster and expense
claims are rows, the claim is the real conditional UPDATE, and the same four functions are faked at book_run's import
site. Assertions on the mock's call chain (the claim RPC's arguments, the flip's and the release's .eq filters) are
asserted on what they cause: the claim held while posting, a foreign claim left untouched, the claim cleared."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.dates import today_iso_stockholm
from api.models.user import User
from api.salary import book_run
from api.salary.rows import sqlstate
from api.tests.salary.conftest import (
  insert_employee,
  insert_line_item,
  insert_row,
  insert_run,
  insert_run_employee,
  journal_entry_ids,
  make_company,
  refuse,
  row,
  salary_entry,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TOTALS = {"total_gross": 30000, "total_tax": 7000, "total_net": 23000, "total_avgifter": 9426, "total_vacation_accrual": 0}
ZERO = {"total_gross": 0, "total_tax": 0, "total_net": 0, "total_avgifter": 0}
SRE = {
  "gross_salary": 30000,
  "tax_withheld": 7000,
  "net_salary": 23000,
  "avgifter_amount": 9426,
  "avgifter_rate": Decimal("0.3142"),
  "vacation_accrual": 0,
  "vacation_accrual_avgifter": 0,
  "calculation_breakdown": '{"steps": []}',
}
EMPLOYEE = {"first_name": "Anna", "last_name": "Svensson", "clearing_number": "8327", "bank_account_number": "123456789", "email": "anna@example.se"}


class RecordingLog:
  """The TS's `log` of vi.fn()s: every call as (level, message, fields)."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, str, dict[str, Any]]] = []

  def _record(self, level: str) -> Callable[..., None]:
    def call(message: str, *args: Any, **fields: Any) -> None:
      self.calls.append((level, message, fields))

    return call

  def __getattr__(self, level: str) -> Callable[..., None]:
    return self._record(level)

  def errors(self) -> list[tuple[str, dict[str, Any]]]:
    return [(m, f) for level, m, f in self.calls if level == "error"]


@pytest.fixture
def log() -> RecordingLog:
  return RecordingLog()


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, posting: dict[str, Any]) -> dict[str, Any]:
  """The TS's vi.mocks: the posting (je-1, je-2 unless a case sets another result), the vacation ledger sync, the YTD
  refresh, the expense-claim settle, and a spy on the booking claim."""
  state: dict[str, Any] = {"ytd": [], "settle": [], "settle_result": None, "sync": [], "claims": []}

  async def refresh_run_ytd(session: AsyncSession, *, company_id: Any, salary_run_id: str) -> dict[str, Any]:
    state["ytd"].append({"company_id": company_id, "salary_run_id": salary_run_id})
    return {"ok": True, "updated": 0}

  async def sync(session: AsyncSession, company_id: Any, employee_ids: list[Any]) -> dict[str, Any]:
    state["sync"].append(employee_ids)
    return {"ok": True}

  async def settle(session: AsyncSession, *, company_id: Any, user_id: Any, salary_run_id: str) -> dict[str, Any]:
    state["settle"].append({"company_id": company_id, "user_id": user_id, "salary_run_id": salary_run_id})
    return state["settle_result"] or {"ok": True, "data": {"claim_count": 1, "already_settled": 0, "total_sek": 500, "batches": []}}

  claim = book_run.claim_salary_run_booking

  async def spy_claim(session: AsyncSession, company_id: Any, salary_run_id: str) -> dict[str, Any]:
    state["claims"].append({"company_id": company_id, "salary_run_id": salary_run_id})
    return await claim(session, company_id, salary_run_id)

  monkeypatch.setattr(book_run, "refresh_run_ytd", refresh_run_ytd)
  monkeypatch.setattr(book_run, "sync_vacation_ledger_for_employees", sync)
  monkeypatch.setattr(book_run, "settle_expense_claims_for_booked_run", settle)
  monkeypatch.setattr(book_run, "claim_salary_run_booking", spy_claim)
  return state


@pytest_asyncio.fixture
async def entries(session: AsyncSession, user: User, company: UUID, posting: dict[str, Any]) -> list[str]:
  """je-1 and je-2: posted entries for the faked posting to answer (the *_entry_id foreign keys need rows)."""
  ids = await journal_entry_ids(session, user, company, 2)
  posting["result"] = {"salaryEntry": {"id": ids[0]}, "avgifterEntry": {"id": ids[1]}, "vacationEntry": None, "pensionEntry": None}
  return ids


async def make_run(session: AsyncSession, user: User, company: UUID, status: str = "review", **values: Any) -> UUID:
  run_id = await insert_run(session, company, user.id, period_month=6, status=status, voucher_series="L", **{**TOTALS, **values})
  await session.execute(text("UPDATE salary_runs SET calculation_params = CAST(:p AS jsonb) WHERE id = :r"), {"p": '{"slpRate": 0.2426}', "r": run_id})
  return run_id


async def add_employee(session: AsyncSession, user: User, company: UUID, run_id: UUID, employee: dict[str, Any] | None = None, **sre: Any) -> tuple[UUID, UUID]:
  eid = await insert_employee(session, company, user.id, **{**EMPLOYEE, **(employee or {})})
  sre_id = await insert_run_employee(session, company, run_id, eid, **{**SRE, **sre})
  return eid, sre_id


async def link_claim(session: AsyncSession, user: User, company: UUID, eid: UUID, sre_id: UUID, amount: Decimal, status: str = "registered") -> UUID:
  """An expense claim repaid with the salary: the claim row and the payslip line that carries it. A paid claim was paid
  out by bank in a payout batch of its own."""
  batch = None
  if status == "paid":
    batch = await insert_row(
      session,
      "expense_payout_batches",
      {
        "company_id": company,
        "user_id": user.id,
        "employee_id": eid,
        "claimant_name": "Anna Svensson",
        "payout_date": date(2026, 6, 10),
        "cash_account": "1930",
        "liability_account": "2820",
        "total_sek": amount,
      },
    )
  claim = await insert_row(
    session,
    "expense_claims",
    {
      "company_id": company,
      "user_id": user.id,
      "employee_id": eid,
      "claimant_name": "Anna Svensson",
      "description": "Kabel",
      "expense_date": date(2026, 6, 1),
      "amount_sek": amount,
      "expense_account": "5410",
      "liability_account": "2820",
      "status": status,
      "payout_batch_id": batch,
    },
  )
  await insert_line_item(session, company, sre_id, item_type="expense_reimbursement", amount=amount, account_number="2820", source_expense_claim_id=claim)
  return claim


async def hold_claim(session: AsyncSession, run_id: UUID) -> str:
  """Another call holds a live booking claim on the run."""
  return str(
    (
      await session.execute(
        text("UPDATE salary_runs SET booking_claim_id = gen_random_uuid(), booking_claimed_at = clock_timestamp() WHERE id = :r RETURNING booking_claim_id"),
        {"r": run_id},
      )
    ).scalar_one()
  )


async def book(session: AsyncSession, user: User, company: UUID, run_id: UUID, log: RecordingLog) -> dict[str, Any]:
  return await book_run.book_paid_salary_run(session, company_id=company, user_id=user.id, salary_run_id=str(run_id), log=log)


async def preview(session: AsyncSession, company: UUID, run_id: UUID) -> dict[str, Any]:
  return await book_run.preview_paid_salary_run_booking(session, company_id=company, salary_run_id=str(run_id))


async def advance(session: AsyncSession, user: User, company: UUID, run_id: UUID, log: RecordingLog) -> dict[str, Any]:
  return await book_run.advance_and_book_salary_run(session, company_id=company, user_id=user.id, salary_run_id=str(run_id), log=log)


def types(emitted: list[dict[str, Any]]) -> list[str]:
  return [e["type"] for e in emitted]


class TestAdvanceAndBookSalaryRun:
  async def test_refuses_an_already_booked_run(self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any]) -> None:
    run_id = await make_run(session, user, company, status="booked")
    result = await advance(session, user, company, run_id, log)
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_ALREADY_BOOKED")

  async def test_blocks_a_draft_run_whose_roster_lacks_a_calculation(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="draft")
    await add_employee(session, user, company, run_id, calculation_breakdown=None)
    result = await advance(session, user, company, run_id, log)
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_NOT_CALCULATED")
    assert result["details"]["employees"] == ["Anna Svensson"]
    assert posting["calls"] == []

  async def test_walks_review_approved_paid_booked_and_surfaces_bank_detail_warnings(
    self,
    session: AsyncSession,
    user: User,
    company: UUID,
    log: RecordingLog,
    fakes: dict[str, Any],
    posting: dict[str, Any],
    entries: list[str],
    emitted: list[dict[str, Any]],
  ) -> None:
    run_id = await make_run(session, user, company, status="review")
    await add_employee(session, user, company, run_id, {"clearing_number": None})
    result = await advance(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert result["data"]["entryIds"] == entries
    assert result["data"]["nollkorning"] is False
    assert any("Bankuppgifter saknas" in w for w in result["data"]["warnings"])
    assert len(posting["calls"]) == 1
    assert "salary_run.approved" in types(emitted)
    assert "salary_run.booked" in types(emitted)
    assert (await row(session, "salary_runs", run_id))["status"] == "booked"

  async def test_warns_by_name_when_stored_bank_details_name_no_payable_account_without_the_number(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="review")
    # Invented number: 11 digits that do not repeat the clearing.
    await add_employee(session, user, company, run_id, {"clearing_number": "5037", "bank_account_number": "96123456789"})
    result = await advance(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert any("kontonumret är ogiltigt" in w for w in result["data"]["warnings"])
    assert "96123456789" not in " ".join(result["data"]["warnings"])

  async def test_books_a_paid_zero_total_run_as_nollkorning_without_journal_entries(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", **ZERO)
    result = await advance(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert (result["data"]["nollkorning"], result["data"]["entryIds"], result["data"]["warnings"]) == (True, [], [])
    assert posting["calls"] == []
    assert "salary_run.booked" in types(emitted)

  async def test_needs_no_bank_details_for_an_employee_with_nothing_to_pay_out(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company)
    await add_employee(session, user, company, run_id, {"clearing_number": None, "bank_account_number": None}, net_salary=0, tax_withheld=0)
    result = await advance(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert result["data"]["warnings"] == []

  async def test_announces_the_approval_once_the_run_is_booked_before_salary_run_booked(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], entries: list[str], emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await make_run(session, user, company)
    await add_employee(session, user, company, run_id)
    result = await advance(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert types(emitted) == ["salary_run.approved", "salary_run.booked"]


class TestBookPaidSalaryRun:
  async def test_answers_not_paid_with_the_current_status(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="approved")
    result = await book(session, user, company, run_id, log)
    assert (result["ok"], result["code"], result["details"]) == (False, "SALARY_RUN_BOOK_NOT_PAID", {"current_status": "approved"})

  async def test_answers_not_found_for_a_run_outside_the_company(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    other_company = await make_company(session, user, name="Annat AB", active=False)
    result = await book(session, user, other_company, run_id, log)
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_NOT_FOUND")

  async def test_books_a_paid_run_and_returns_the_entry_ids(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    result = await book(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert result["data"]["entryIds"] == entries
    # Booking is the last chance to correct the payslip's Ackumulerat block before the run becomes immutable.
    assert fakes["ytd"] == [{"company_id": company, "salary_run_id": str(run_id)}]
    assert len(posting["calls"]) == 1
    assert posting["calls"][0]["calculation_params"] == {"slpRate": 0.2426}


class TestPreviewPaidSalaryRunBooking:
  async def test_previews_the_verifikationer_the_booking_would_post(
    self, session: AsyncSession, user: User, company: UUID, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    result = await preview(session, company, run_id)
    assert result["ok"] is True, result
    assert {k: v for k, v in result["data"].items() if k != "note"} == {
      "id": str(run_id),
      "would_advance_status_from": "paid",
      "would_advance_status_to": "booked",
      "nollkorning": False,
      "would_post_entries": ["salary (gross + tax withholding + net payment)", "arbetsgivaravgifter"],
    }
    assert (fakes["claims"], posting["calls"]) == ([], [])
    assert (await row(session, "salary_runs", run_id))["status"] == "paid"

  async def test_answers_not_paid_like_the_booking_does(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await make_run(session, user, company)
    result = await preview(session, company, run_id)
    assert result == {"ok": False, "code": "SALARY_RUN_BOOK_NOT_PAID", "details": {"current_status": "review"}}

  async def test_previews_the_vacation_accrual_and_the_pension_provision(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await make_run(session, user, company, status="paid")
    _, sre = await add_employee(session, user, company, run_id, vacation_accrual=3600)
    await insert_line_item(session, company, sre, item_type="gross_deduction_pension", amount=-1000, is_gross_deduction=True)
    assert (await preview(session, company, run_id))["data"]["would_post_entries"][-2:] == ["vacation accrual", "pension provision and SLP"]

  async def test_previews_a_nollkorning_without_verifikat(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await preview(session, company, await make_run(session, user, company, status="paid", **ZERO))
    assert (result["data"]["nollkorning"], result["data"]["would_post_entries"]) == (True, [])


class TestARunWhoseOnlyAmountIsAFormansvarde:
  """crm#1596: nothing is paid, withheld or expensed, so there is no salary voucher, but the avgifter on the benefit
  are booked and the run is no nollkörning."""

  async def _run(self, session: AsyncSession, user: User, company: UUID) -> UUID:
    run_id = await make_run(session, user, company, status="paid", total_gross=0, total_tax=0, total_net=0, total_avgifter=Decimal("93.95"))
    _, sre = await add_employee(session, user, company, run_id, gross_salary=0, tax_withheld=0, net_salary=0, avgifter_amount=Decimal("93.95"))
    await insert_line_item(session, company, sre, item_type="benefit_other", amount=299)
    return run_id

  async def test_books_the_avgifter_voucher_alone_and_leaves_salary_entry_id_unset(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await self._run(session, user, company)
    posting["result"] = {"salaryEntry": None, "avgifterEntry": {"id": entries[1]}, "vacationEntry": None, "pensionEntry": None}
    result = await book(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert (result["data"]["entryIds"], result["data"]["nollkorning"], result["data"]["salaryVoucherNumber"]) == ([entries[1]], False, None)
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], str(stored["avgifter_entry_id"]), stored["salary_entry_id"]) == ("booked", entries[1], None)

  async def test_previews_only_the_arbetsgivaravgifter_verifikat(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await preview(session, company, await self._run(session, user, company))
    assert (result["data"]["nollkorning"], result["data"]["would_post_entries"]) == (False, ["arbetsgivaravgifter"])


class TestBookPaidSalaryRunUtlagg:
  """Utlägg repaid with the salary (#2331)."""

  async def test_refuses_to_post_anything_when_a_linked_claim_is_no_longer_open(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", total_net=23500)
    eid, sre = await add_employee(session, user, company, run_id, net_salary=23500)
    claim = await link_claim(session, user, company, eid, sre, Decimal(500), status="paid")  # paid by bank meanwhile
    result = await book(session, user, company, run_id, log)
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_EXPENSE_CLAIM_NOT_OPEN")
    assert result["details"] == {"claims": [{"claim_id": str(claim), "reason": "not_open"}]}
    assert posting["calls"] == []
    assert fakes["settle"] == []

  async def test_posts_the_verifikat_books_the_run_then_settles_the_claims_against_it(
    self,
    session: AsyncSession,
    user: User,
    company: UUID,
    log: RecordingLog,
    fakes: dict[str, Any],
    posting: dict[str, Any],
    entries: list[str],
    emitted: list[dict[str, Any]],
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", total_net=23500)
    eid, sre = await add_employee(session, user, company, run_id, net_salary=23500)
    await link_claim(session, user, company, eid, sre, Decimal("500.00"))
    result = await book(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert len(posting["calls"]) == 1
    assert fakes["settle"] == [{"company_id": company, "user_id": user.id, "salary_run_id": str(run_id)}]
    assert "salary_run.booked" in types(emitted)

  async def test_keeps_the_booking_and_logs_loudly_when_the_settle_step_fails_after_posting(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", total_net=23500)
    eid, sre = await add_employee(session, user, company, run_id, net_salary=23500)
    await link_claim(session, user, company, eid, sre, Decimal(500))
    fakes["settle_result"] = {"ok": False, "code": "SETTLE_FAILED", "detail": "boom"}
    result = await book(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert any("NOT settled" in m and f["salaryRunId"] == str(run_id) and f["code"] == "SETTLE_FAILED" for m, f in log.errors())

  async def test_never_touches_the_settle_step_for_a_run_without_linked_lines(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    result = await book(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert fakes["settle"] == []

  async def test_posts_a_run_that_only_repays_utlagg_instead_of_treating_it_as_a_nollkorning(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", total_gross=0, total_tax=0, total_net=800, total_avgifter=0)
    eid, sre = await add_employee(session, user, company, run_id, gross_salary=0, tax_withheld=0, net_salary=800, avgifter_amount=0)
    await link_claim(session, user, company, eid, sre, Decimal(800))
    # No avgifter in an utlägg-only run: the posting makes no avgifter voucher, and the run records none.
    posting["result"] = {"salaryEntry": {"id": entries[0]}, "avgifterEntry": None, "vacationEntry": None, "pensionEntry": None}
    result = await book(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert result["data"]["nollkorning"] is False
    assert result["data"]["entryIds"] == [entries[0]]
    assert len(posting["calls"]) == 1
    assert len(fakes["settle"]) == 1
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], str(stored["salary_entry_id"]), stored["avgifter_entry_id"]) == ("booked", entries[0], None)


class TestSalaryRunBookingClaim:
  """accounted#3251: the run is claimed in the database before anything is posted, and only the claim holder can
  flip it to booked."""

  async def test_claims_the_run_with_company_and_run_id_before_posting(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    held_while_posting: list[Any] = []

    async def observe(s: AsyncSession, run: dict[str, Any]) -> None:
      held_while_posting.append((await row(s, "salary_runs", run_id))["booking_claim_id"])

    posting["hook"] = observe
    result = await book(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert fakes["claims"] == [{"company_id": company, "salary_run_id": str(run_id)}]
    assert len(held_while_posting) == 1 and held_while_posting[0] is not None

  async def test_answers_salary_run_booking_in_progress_and_posts_nothing_when_another_call_holds_the_run(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    foreign = await hold_claim(session, run_id)
    result = await book(session, user, company, run_id, log)
    assert result == {"ok": False, "code": "SALARY_RUN_BOOKING_IN_PROGRESS"}
    assert posting["calls"] == []
    assert fakes["ytd"] == []
    assert emitted == []
    # It never held the claim, so it neither flips nor releases the run.
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], str(stored["booking_claim_id"])) == ("paid", foreign)

  async def test_answers_salary_run_already_booked_when_the_concurrent_call_already_booked_the_run(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    load_roster = book_run._load_roster

    async def booked_meanwhile(s: AsyncSession, company_id: Any, salary_run_id: str) -> dict[str, Any]:
      loaded = await load_roster(s, company_id, salary_run_id)
      await s.execute(text("UPDATE salary_runs SET status = 'booked' WHERE id = :r"), {"r": run_id})
      return loaded

    monkeypatch.setattr(book_run, "_load_roster", booked_meanwhile)
    result = await book(session, user, company, run_id, log)
    assert result == {"ok": False, "code": "SALARY_RUN_ALREADY_BOOKED"}
    assert posting["calls"] == []

  async def test_surfaces_a_failed_claim_call_as_a_database_error_without_posting(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    await refuse(session, "salary_runs", "BEFORE UPDATE", "row-level security: no write access", errcode="42501")
    result = await book(session, user, company, run_id, log)
    assert (result["ok"], result["code"], set(result)) == (False, "SALARY_RUN_BOOK_FAILED", {"ok", "code", "dbError"})
    assert sqlstate(result["dbError"]) == "42501"
    assert posting["calls"] == []

  async def test_flips_to_booked_only_for_the_claim_holder_and_clears_the_claim_in_the_same_update(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    result = await book(session, user, company, run_id, log)
    assert result["ok"] is True, result
    stored = await row(session, "salary_runs", run_id)
    assert stored["status"] == "booked"
    assert (str(stored["salary_entry_id"]), str(stored["avgifter_entry_id"]), stored["booked_by"]) == (entries[0], entries[1], user.id)
    assert (stored["booking_claim_id"], stored["booking_claimed_at"]) == (None, None)

  async def test_claims_a_nollkorning_too_and_flips_it_with_the_same_filters(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", **ZERO)
    result = await book(session, user, company, run_id, log)
    assert result["ok"] is True, result
    assert result["data"]["nollkorning"] is True
    assert fakes["claims"] == [{"company_id": company, "salary_run_id": str(run_id)}]
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["booking_claim_id"]) == ("booked", None)

  async def test_reports_a_lost_claim_at_the_flip_as_a_failure_never_as_a_booking(
    self,
    session: AsyncSession,
    user: User,
    company: UUID,
    log: RecordingLog,
    fakes: dict[str, Any],
    posting: dict[str, Any],
    entries: list[str],
    emitted: list[dict[str, Any]],
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    taken_over: list[str] = []

    async def lose_claim(s: AsyncSession, run: dict[str, Any]) -> None:
      taken_over.append(await hold_claim(s, run_id))

    posting["hook"] = lose_claim
    result = await book(session, user, company, run_id, log)
    assert result == {"ok": False, "code": "SALARY_RUN_BOOK_FAILED", "details": {"reason": "booking_claim_lost", "entry_ids": entries}}
    assert emitted == []
    assert any("claim lost" in m and f["salaryRunId"] == str(run_id) and f["entryIds"] == entries for m, f in log.errors())
    # The release is conditional on its own token: the call that took the run over keeps it.
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], str(stored["booking_claim_id"])) == ("paid", taken_over[0])

  async def test_releases_the_claim_when_the_engine_throws_and_rethrows(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    posting["error"] = RuntimeError("period locked")
    with pytest.raises(RuntimeError, match="period locked"):
      await book(session, user, company, run_id, log)
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["booking_claim_id"], stored["booking_claimed_at"]) == ("paid", None, None)

  async def test_releases_the_claim_when_a_pre_posting_check_refuses_the_booking(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", total_net=23500)
    eid, sre = await add_employee(session, user, company, run_id, net_salary=23500)
    await link_claim(session, user, company, eid, sre, Decimal(500), status="paid")
    result = await book(session, user, company, run_id, log)
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_EXPENSE_CLAIM_NOT_OPEN")
    assert posting["calls"] == []
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["booking_claim_id"]) == ("paid", None)

  async def test_makes_the_mcp_advance_walk_wait_for_the_claim_like_every_other_door(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    await hold_claim(session, run_id)
    result = await advance(session, user, company, run_id, log)
    assert result == {"ok": False, "code": "SALARY_RUN_BOOKING_IN_PROGRESS"}
    assert posting["calls"] == []


class TestAdvanceWalkThatDoesNotComplete:
  """book-run.test.ts "a booking that does not complete" (4 cases): the walk is undone unless the ledger holds the run."""

  async def _state(self, session: AsyncSession, run_id: UUID) -> tuple[Any, ...]:
    stored = await row(session, "salary_runs", run_id)
    return stored["status"], stored["paid_at"], stored["approved_by"], stored["booking_claim_id"]

  async def test_hands_a_walked_run_back_to_review_and_announces_no_approval(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await make_run(session, user, company)
    await add_employee(session, user, company, run_id)
    posting["error"] = RuntimeError("Journal entry is not balanced")
    with pytest.raises(RuntimeError, match="not balanced"):
      await advance(session, user, company, run_id, log)
    assert await self._state(session, run_id) == ("review", None, None, None)
    assert "salary_run.approved" not in types(emitted)

  async def test_hands_an_approved_run_back_to_approved_keeping_its_approver(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="approved", approved_by=user.id, total_net=23500)
    eid, sre = await add_employee(session, user, company, run_id, net_salary=23500)
    await link_claim(session, user, company, eid, sre, Decimal(500), status="paid")
    result = await advance(session, user, company, run_id, log)
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_EXPENSE_CLAIM_NOT_OPEN")
    assert posting["calls"] == []
    assert await self._state(session, run_id) == ("approved", None, user.id, None)

  async def test_keeps_the_run_paid_when_a_voucher_of_it_is_in_the_ledger(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="approved")
    await add_employee(session, user, company, run_id)

    async def post_then_fail(s: AsyncSession, run: dict[str, Any]) -> None:
      await salary_entry(s, company, user.id, run_id, [("7210", 30000, 0), ("1930", 0, 30000)])

    posting["hook"] = post_then_fail
    posting["error"] = RuntimeError("transient")
    with pytest.raises(RuntimeError, match="transient"):
      await advance(session, user, company, run_id, log)
    assert (await self._state(session, run_id))[0] == "paid"

  async def test_never_moves_a_run_that_was_already_paid(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    posting["error"] = RuntimeError("period locked")
    with pytest.raises(RuntimeError, match="period locked"):
      await advance(session, user, company, run_id, log)
    assert (await self._state(session, run_id))[0] == "paid"


class TestBookingRefusalsBeforeAnyWrite:
  LOCKED = {"locked": True, "reason": "period_is_closed", "fiscal_period_id": "fp-1"}

  @pytest.fixture
  def locked(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    async def fake(session: AsyncSession, company_id: Any, day: str) -> dict[str, Any]:
      asked.append(day)
      return self.LOCKED

    monkeypatch.setattr(book_run.public_v1, "check_period_lock", fake)
    return asked

  async def test_refuses_a_locked_payment_date_for_both_doors_before_any_status_moves(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], locked: list[str]
  ) -> None:
    details = {"reason": "period_is_closed", "fiscal_period_id": "fp-1", "payment_date": "2026-06-25"}
    paid = await make_run(session, user, company, status="paid")
    review = await make_run(session, user, company, period_year=2025, payment_date="2026-06-25")
    await add_employee(session, user, company, review)
    for result in (await book(session, user, company, paid, log), await advance(session, user, company, review, log)):
      assert (result["ok"], result["code"], result["details"]) == (False, "PERIOD_LOCKED", details)
    assert (await row(session, "salary_runs", review))["status"] == "review"
    assert (fakes["claims"], posting["calls"]) == ([], [])

  async def test_books_a_nollkorning_without_asking_about_the_period(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], locked: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", **ZERO)
    result = await book(session, user, company, run_id, log)
    assert (result["ok"], result["data"]["nollkorning"], result["data"]["salaryVoucherNumber"]) == (True, True, None)
    assert locked == []

  async def test_refuses_a_draft_that_was_never_calculated(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any]
  ) -> None:
    run_id = await insert_run(session, company, user.id, status="draft")
    result = await advance(session, user, company, run_id, log)
    assert (result["ok"], result["code"], result["details"]) == (False, "SALARY_RUN_NOT_CALCULATED", {"employees": []})


class TestPaymentDateStillAhead:
  """crm#1216: the salary verifikat credits the net pay to the bank account on the payment date, so a date still ahead
  needs the caller's confirmation at every door before anything moves."""

  AHEAD = "2999-12-31"

  async def test_book_refuses_without_the_confirmation_before_claiming_or_posting(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", payment_date=self.AHEAD)
    result = await book(session, user, company, run_id, log)
    details = {"payment_date": self.AHEAD, "today": today_iso_stockholm()}
    assert result == {"ok": False, "code": "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED", "details": details}
    assert (fakes["claims"], posting["calls"]) == ([], [])

  async def test_the_preview_answers_the_same_refusal(self, session: AsyncSession, user: User, company: UUID) -> None:
    result = await preview(session, company, await make_run(session, user, company, status="paid", payment_date=self.AHEAD))
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED")

  async def test_books_a_confirmed_run_on_its_payment_date(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", payment_date=self.AHEAD)
    await add_employee(session, user, company, run_id)
    result = await book_run.book_paid_salary_run(
      session, company_id=company, user_id=user.id, salary_run_id=str(run_id), log=log, confirm_payment_date_ahead=True
    )
    assert result["ok"] is True, result
    assert [call["payment_date"] for call in posting["calls"]] == [self.AHEAD]

  async def test_needs_no_confirmation_for_a_run_with_nothing_paid_out(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid", payment_date=self.AHEAD, **ZERO)
    result = await book(session, user, company, run_id, log)
    assert (result["ok"], result["data"]["nollkorning"]) == (True, True)

  async def test_the_walk_refuses_without_the_confirmation_before_any_status_moves(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any]
  ) -> None:
    run_id = await make_run(session, user, company, payment_date=self.AHEAD)
    await add_employee(session, user, company, run_id)
    result = await advance(session, user, company, run_id, log)
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_PAYMENT_DATE_AHEAD_UNCONFIRMED")
    assert (await row(session, "salary_runs", run_id))["status"] == "review"
    assert posting["calls"] == []

  async def test_the_walk_takes_a_confirmed_run_through_to_booked(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, payment_date=self.AHEAD)
    await add_employee(session, user, company, run_id)
    result = await book_run.advance_and_book_salary_run(
      session, company_id=company, user_id=user.id, salary_run_id=str(run_id), log=log, confirm_payment_date_ahead=True
    )
    assert result["ok"] is True, result
    assert len(posting["calls"]) == 1
    assert (await row(session, "salary_runs", run_id))["status"] == "booked"


class TestPersonnelCategoryStamp:
  """The booking stamps each roster row with the category it posts with, before anything is posted, so a booked run's
  Lönejournal keeps the category its verifikat was booked with."""

  async def test_stamps_every_roster_row_then_posts_with_the_same_category(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], entries: list[str]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    categories = ["arbetare", "tjansteman", "arbetare"]
    pnrs = ["190203040000", "199001011234", "198506159876"]
    rows = [
      (await add_employee(session, user, company, run_id, {"personnel_category": c, "personnummer": p}))[1] for c, p in zip(categories, pnrs, strict=True)
    ]
    seen: list[str] = []

    async def observe(s: AsyncSession, run: dict[str, Any]) -> None:
      seen.extend([(await row(s, "salary_run_employees", sre))["personnel_category"] for sre in rows])

    posting["hook"] = observe
    assert (await book(session, user, company, run_id, log))["ok"] is True
    assert seen == categories
    assert [e["personnel_category"] for e in posting["calls"][0]["employees"]] == categories

  async def test_stops_before_posting_when_the_stamp_fails_and_hands_the_claim_back(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], posting: dict[str, Any], emitted: list[dict[str, Any]]
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    await add_employee(session, user, company, run_id)
    await refuse(session, "salary_run_employees", "BEFORE UPDATE", "stamp failed")
    result = await book(session, user, company, run_id, log)
    assert (result["ok"], result["code"]) == (False, "SALARY_RUN_BOOK_FAILED")
    assert (posting["calls"], emitted) == ([], [])
    stored = await row(session, "salary_runs", run_id)
    assert (stored["status"], stored["booking_claim_id"], stored["booking_claimed_at"]) == ("paid", None, None)

  async def test_stamps_a_roster_row_whose_employee_has_no_category_as_tjansteman(
    self, session: AsyncSession, user: User, company: UUID, log: RecordingLog, fakes: dict[str, Any], entries: list[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    run_id = await make_run(session, user, company, status="paid")
    _, sre = await add_employee(session, user, company, run_id, {"personnel_category": "arbetare"})
    load_roster = book_run._load_roster

    # employees.personnel_category is NOT NULL: the roster read is where a missing one can come from.
    async def without_category(s: AsyncSession, company_id: Any, salary_run_id: str) -> dict[str, Any]:
      loaded = await load_roster(s, company_id, salary_run_id)
      for loaded_row in loaded["data"]:
        loaded_row["employee"]["personnel_category"] = None
      return loaded

    monkeypatch.setattr(book_run, "_load_roster", without_category)
    assert (await book(session, user, company, run_id, log))["ok"] is True
    assert (await row(session, "salary_run_employees", sre))["personnel_category"] == "tjansteman"
