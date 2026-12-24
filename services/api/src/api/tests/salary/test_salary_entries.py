"""Port of src/lib/salary/__tests__/salary-entries.test.ts (82 cases): build_salary_run_entry_lines,
salary_run_data_from_rows and create_salary_run_entries.

The TS mocked the engine (createDraftEntry / commitEntry / cancelDraftEntry) with an in-memory ledger and served the
cash account, chart and resume lookups from a mock client. Here the run posts through the real engine into the real
ledger: the engine functions are wrapped at journal_entry_batch's import site only to record each voucher's input and
the call order, and to refuse a voucher where the TS's failDraft / failCommit did. The primary cash account, the
required dimension rules and the stale / duplicate / reversed vouchers a retry meets are rows; the read error of the
resume lookup is a table the statement cannot reach.

The negative avgifter month asserts on build_salary_run_entry_lines instead of a booking, with the same scenario and
expected values: its salary voucher (the TS's makeEmployee keeps tax 7 000 and net 23 000 next to a negative gross)
does not balance, which the mocked engine let through and the real one refuses. For the same reason "line items and
the base remainder follow the employee bag" sets the net to 25 000: the TS's makeEmployee net 23 000 against gross
32 000 (30 000 base plus 2 000 overtime) leaves the voucher 2 000 short, so the net carries the overtime and the
asserted debit legs keep the TS values. "keeps the base remainder correct next to other line items" already balances in
the TS and is ported unchanged. The regionalt stöd cap case (gross 30 000,99) sets the net to 23 000,99 likewise.
"""

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.service import AccountsNotInChartError
from api.dimensions.errors import MandatoryDimensionMissingError
from api.models.user import User
from api.money import to_double
from api.salary import salary_entries
from api.salary.benefit_payments import BENEFIT_ITEM_TYPES
from api.salary.salary_entries import (
  MissingSlpRateError,
  SalaryEntriesError,
  SalaryRunPartiallyBookedError,
  build_salary_run_entry_lines,
  create_salary_run_entries,
  salary_run_data_from_rows,
)
from api.salary.vacation_liability_remeasure import VacationLiabilityRemeasureError
from api.tests.ledger.conftest import insert_dimension, insert_period
from api.tests.salary.conftest import insert_run, refuse, rename_table, salary_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def amount(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def lines_on(entry: dict[str, Any], account: str) -> list[dict[str, Any]]:
  return [line for line in entry["lines"] if line["account_number"] == account]


def assert_balanced(entry: dict[str, Any]) -> None:
  debit = sum(amount(line["debit_amount"]) for line in entry["lines"])
  credit = sum(amount(line["credit_amount"]) for line in entry["lines"])
  assert abs(debit - credit) < 0.005


def make_employee(**overrides: Any) -> dict[str, Any]:
  employee: dict[str, Any] = {
    "employee_id": "emp-1",
    "employment_type": "employee",
    "gross_salary": 30000,
    "tax_withheld": 7000,
    "net_salary": 23000,
    "avgifter_amount": 9426,
    "avgifter_rate": 0.3142,
    "avgifter_basis": 30000,
    "avgifter_category": "standard",
    "vacation_accrual": 0,
    "vacation_accrual_avgifter": 0,
    "line_items": [],
  }
  employee.update(overrides)
  return employee


def make_run(employees: list[dict[str, Any]], run_id: Any = "run-1") -> dict[str, Any]:
  return {
    "id": str(run_id),
    "period_year": 2026,
    "period_month": 6,
    "payment_date": "2026-06-25",
    "voucher_series": "L",
    "total_gross": sum(e["gross_salary"] for e in employees),
    "total_tax": sum(e["tax_withheld"] for e in employees),
    "total_net": sum(e["net_salary"] for e in employees),
    "total_avgifter": sum(e["avgifter_amount"] for e in employees),
    "total_vacation_accrual": sum(e["vacation_accrual"] for e in employees),
    "calculation_params": {"slpRate": 0.2426},
    "employees": employees,
  }


def item(item_type: str, value: float, account: str | None = None, *, net: bool = False, gross: bool = False) -> dict[str, Any]:
  return {"item_type": item_type, "amount": value, "account_number": account, "is_net_deduction": net, "is_gross_deduction": gross}


class Booking:
  """One company with a 2026 fiscal period and a draft run, booked through the real engine. `drafted` holds each
  voucher input create_draft_entry received, `calls` the order of draft/commit calls, `cancelled` the cancelled
  draft ids; `fail_draft` / `fail_commit` refuse a voucher by its input, as the TS's fake engine did."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, run_id: UUID) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.run_id = run_id
    self.drafted: list[dict[str, Any]] = []
    self.draft_ids: list[str] = []
    self.calls: list[str] = []
    self.commits = 0
    self.cancelled: list[str] = []
    self.fail_draft: Callable[[dict[str, Any]], bool] | None = None
    self.fail_commit: Callable[[dict[str, Any]], bool] | None = None
    self._inputs: dict[str, dict[str, Any]] = {}

  def run(self, employees: list[dict[str, Any]]) -> dict[str, Any]:
    return make_run(employees, self.run_id)

  async def book(self, run: dict[str, Any]) -> dict[str, Any]:
    return await create_salary_run_entries(self.session, self.company, self.user.id, run)

  def clear_calls(self) -> None:
    self.drafted.clear()
    self.calls.clear()
    self.commits = 0

  def entry(self, pattern: str) -> dict[str, Any]:
    found = next((input_ for input_ in self.drafted if pattern in input_["description"]), None)
    if found is None:
      raise AssertionError(f'no entry matching "{pattern}"')
    return found

  async def posted(self, run_id: UUID | None = None) -> list[dict[str, Any]]:
    """The run's posted vouchers in the ledger, in voucher order (the TS's fake.ledger)."""
    result = await self.session.execute(
      text("""
        SELECT id::text, description FROM journal_entries
        WHERE company_id = :c AND source_type = 'salary_payment' AND source_id = :r AND status = 'posted'
        ORDER BY voucher_number
      """),
      {"c": self.company, "r": run_id or self.run_id},
    )
    return [dict(row) for row in result.mappings()]

  async def posted_descriptions(self) -> list[str]:
    return [row["description"] for row in await self.posted()]

  async def add_cash_account(self, ledger_account: str, *, primary: bool = False, enabled: bool = True, currency: str = "SEK") -> None:
    await self.session.execute(
      text("""
        INSERT INTO cash_accounts (company_id, ledger_account, currency, is_primary, enabled, source)
        VALUES (:c, :l, :cur, :p, :e, 'manual')
      """),
      {"c": self.company, "l": ledger_account, "cur": currency, "p": primary, "e": enabled},
    )

  async def add_chart_account(self, number: str, name: str, account_type: str, normal_balance: str, *, active: bool = True) -> None:
    await self.session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, is_active)
        VALUES (:u, :c, :n, :name, :class, :group, :t, :b, :active)
      """),
      {
        "u": self.user.id,
        "c": self.company,
        "n": number,
        "name": name,
        "class": int(number[0]),
        "group": number[:2],
        "t": account_type,
        "b": normal_balance,
        "active": active,
      },
    )

  async def require_project_on(self, *accounts: str) -> None:
    """An active 'required' Projekt (dimension 6) rule on each account."""
    project = await insert_dimension(self.session, self.company, 6, "Projekt", resets_annually=False)
    for account in accounts:
      await self.session.execute(
        text("""
          INSERT INTO account_dimension_rules (company_id, account_number, dimension_id, rule_type, is_active)
          VALUES (:c, :a, :d, 'required', true)
        """),
        {"c": self.company, "a": account, "d": project},
      )

  async def seed_posted(self, lines: list[dict[str, Any]], *, voucher_number: int, entry_date: str = "2026-06-25") -> UUID:
    """A posted salary_payment voucher of the run, as an earlier booking attempt left it."""
    return await salary_entry(
      self.session,
      self.company,
      self.user.id,
      self.run_id,
      [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines],
      description="Lön 2026-06",
      voucher_series="L",
      voucher_number=voucher_number,
      entry_date=entry_date,
    )


@pytest_asyncio.fixture
async def booking(session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> Booking:
  await insert_period(session, company, user.id)
  run_id = await insert_run(session, company, user.id, period_month=6)
  state = Booking(session, company, user, run_id)
  # The seeded company of the TS's makeSupabase(): 1930 Företagskonto, enabled SEK, primary.
  await state.add_cash_account("1930", primary=True)

  real_draft, real_commit, real_cancel = engine.create_draft_entry, engine.commit_entry, engine.cancel_draft_entry

  async def create_draft_entry(session: AsyncSession, company_id: Any, user_id: Any, input_: dict[str, Any], **kwargs: Any) -> Any:
    state.drafted.append(input_)
    state.calls.append("draft")
    if state.fail_draft is not None and state.fail_draft(input_):
      raise RuntimeError(f"draft refused: {input_['description']}")
    draft = await real_draft(session, company_id, user_id, input_, **kwargs)
    state.draft_ids.append(draft["id"])
    state._inputs[draft["id"]] = input_
    return draft

  async def commit_entry(session: AsyncSession, company_id: Any, user_id: Any, entry_id: str, *args: Any, **kwargs: Any) -> Any:
    state.calls.append("commit")
    state.commits += 1
    if state.fail_commit is not None and state.fail_commit(state._inputs[entry_id]):
      raise RuntimeError(f"commit failed: {state._inputs[entry_id]['description']}")
    return await real_commit(session, company_id, user_id, entry_id, *args, **kwargs)

  async def cancel_draft_entry(session: AsyncSession, company_id: Any, user_id: Any, entry_id: str) -> Any:
    state.cancelled.append(entry_id)
    return await real_cancel(session, company_id, user_id, entry_id)

  monkeypatch.setattr(engine, "create_draft_entry", create_draft_entry)
  monkeypatch.setattr(engine, "commit_entry", commit_entry)
  monkeypatch.setattr(engine, "cancel_draft_entry", cancel_draft_entry)
  return state


class TestNetDeductions:
  @pytest.mark.asyncio
  async def test_credits_a_union_fee_liability_and_keeps_the_salary_entry_balanced(self, booking: Booking) -> None:
    run = booking.run([make_employee(gross_salary=40000, tax_withheld=12000, net_salary=27500, line_items=[item("net_deduction_union", -500, net=True)])])
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    assert amount(lines_on(salary, "7210")[0]["debit_amount"]) == 40000
    assert amount(lines_on(salary, "2710")[0]["credit_amount"]) == 12000
    assert amount(lines_on(salary, "1930")[0]["credit_amount"]) == 27500
    assert amount(lines_on(salary, "2794")[0]["credit_amount"]) == 500
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_uses_bas_specific_defaults_and_preserves_an_explicit_account_override(self, booking: Booking) -> None:
    run = booking.run(
      [
        make_employee(
          gross_salary=40000,
          tax_withheld=10000,
          net_salary=28000,
          line_items=[
            item("net_deduction_advance", -200, net=True),
            item("net_deduction_union", -300, net=True),
            item("net_deduction_benefit_payment", -400, net=True),
            item("net_deduction_other", -500, net=True),
            item("net_deduction_other", -600, "2890", net=True),
          ],
        )
      ]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    assert amount(lines_on(salary, "1613")[0]["credit_amount"]) == 200
    assert amount(lines_on(salary, "2794")[0]["credit_amount"]) == 300
    assert amount(lines_on(salary, "7385")[0]["credit_amount"]) == 400
    assert amount(lines_on(salary, "2799")[0]["credit_amount"]) == 500
    assert amount(lines_on(salary, "2890")[0]["credit_amount"]) == 600
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_a_fully_paid_car_benefit_books_a_balanced_verifikat(self, booking: Booking) -> None:
    """Salary in full, payment credited, benefit value not booked: salary 48 000, bilförmån 6 664 and a payment of
    the same amount; tax on 48 000, net = 48 000 - 10 050 - 6 664."""
    run = booking.run(
      [
        make_employee(
          gross_salary=48000,
          tax_withheld=10050,
          net_salary=31286,
          avgifter_basis=48000,
          avgifter_amount=15081.6,
          line_items=[
            item("monthly_salary", 48000),
            item("benefit_car", 6664),
            item("net_deduction_benefit_payment", -6664, net=True),
          ],
        )
      ]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    assert amount(lines_on(salary, "7210")[0]["debit_amount"]) == 48000
    # The employee's payment for the benefit is the only 7385 line, a credit; the förmånsvärde is never booked.
    assert len(lines_on(salary, "7385")) == 1
    assert amount(lines_on(salary, "7385")[0]["credit_amount"]) == 6664
    assert amount(lines_on(salary, "7385")[0]["debit_amount"]) == 0
    assert amount(lines_on(salary, "2710")[0]["credit_amount"]) == 10050
    assert amount(lines_on(salary, "1930")[0]["credit_amount"]) == 31286
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_a_payment_that_names_its_benefit_credits_that_benefits_account_bostad_7381_not_7385(self, booking: Booking) -> None:
    run = booking.run(
      [
        make_employee(
          gross_salary=48000,
          tax_withheld=10050,
          net_salary=33950,
          avgifter_basis=48000,
          avgifter_amount=15081.6,
          line_items=[
            item("monthly_salary", 48000),
            item("benefit_housing", 4000),
            {**item("net_deduction_benefit_payment", -4000, net=True), "benefit_type": "housing"},
          ],
        )
      ]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    assert amount(lines_on(salary, "7381")[0]["credit_amount"]) == 4000
    assert lines_on(salary, "7385") == []
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_books_a_positive_correction_as_a_debit_repayment(self, booking: Booking) -> None:
    run = booking.run([make_employee(net_salary=23200, line_items=[item("net_deduction_union", 200, net=True)])])
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    assert amount(lines_on(salary, "2794")[0]["debit_amount"]) == 200
    assert amount(lines_on(salary, "2794")[0]["credit_amount"]) == 0
    assert_balanced(salary)


def rounding_item(value: float) -> dict[str, Any]:
  return item("oresavrundning", value, "3740")


class TestOresavrundning:
  @pytest.mark.asyncio
  async def test_debits_3740_for_the_rounding_without_shrinking_the_base_salary_line(self, booking: Booking) -> None:
    run = booking.run([make_employee(tax_withheld=7000.3, net_salary=23000, line_items=[rounding_item(0.3)])])
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    assert amount(lines_on(salary, "7210")[0]["debit_amount"]) == 30000
    assert amount(lines_on(salary, "3740")[0]["debit_amount"]) == 0.3
    assert amount(lines_on(salary, "2710")[0]["credit_amount"]) == 7000.3
    assert amount(lines_on(salary, "1930")[0]["credit_amount"]) == 23000
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_keeps_the_base_remainder_correct_next_to_other_line_items(self, booking: Booking) -> None:
    run = booking.run(
      [make_employee(gross_salary=32000, tax_withheld=8000.55, net_salary=24000, line_items=[item("overtime", 2000, "7281"), rounding_item(0.55)])]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    assert amount(lines_on(salary, "7281")[0]["debit_amount"]) == 2000
    # Remainder is gross - overtime, NOT gross - overtime - rounding.
    assert amount(lines_on(salary, "7210")[0]["debit_amount"]) == 30000
    assert amount(lines_on(salary, "3740")[0]["debit_amount"]) == 0.55
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_tags_the_rounding_line_with_the_employee_dimensions_bag_and_aggregates_per_bag(self, booking: Booking) -> None:
    run = booking.run(
      [
        make_employee(employee_id="a", tax_withheld=7000.3, default_dimensions={"1": "KS01"}, line_items=[rounding_item(0.3)]),
        make_employee(employee_id="b", tax_withheld=7000.6, default_dimensions={"1": "KS01"}, line_items=[rounding_item(0.6)]),
      ]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    rounding_lines = lines_on(salary, "3740")
    assert len(rounding_lines) == 1
    assert amount(rounding_lines[0]["debit_amount"]) == 0.9
    assert rounding_lines[0]["dimensions"] == {"1": "KS01"}
    assert_balanced(salary)


class TestDimensionsPropagation:
  @pytest.mark.asyncio
  async def test_splits_the_salary_expense_per_employee_bag_tax_and_bank_legs_stay_untagged(self, booking: Booking) -> None:
    run = booking.run(
      [
        make_employee(employee_id="a", default_dimensions={"1": "KS01"}),
        make_employee(employee_id="b", default_dimensions={"1": "KS02", "6": "P001"}),
        make_employee(employee_id="c"),
      ]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    salary_lines = lines_on(salary, "7210")
    assert len(salary_lines) == 3
    assert [line.get("dimensions") for line in salary_lines] == [{"1": "KS01"}, {"1": "KS02", "6": "P001"}, None]
    for line in salary_lines:
      assert amount(line["debit_amount"]) == 30000

    tax_line = lines_on(salary, "2710")[0]
    assert amount(tax_line["credit_amount"]) == 21000
    assert "dimensions" not in tax_line
    bank_line = lines_on(salary, "1930")[0]
    assert amount(bank_line["credit_amount"]) == 69000
    assert "dimensions" not in bank_line
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_employees_sharing_a_bag_aggregate_onto_one_line_and_a_dimension_less_run_books_like_before(
    self, booking: Booking, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run = booking.run([make_employee(employee_id="a", default_dimensions={"1": "KS01"}), make_employee(employee_id="b", default_dimensions={"1": "KS01"})])
    await booking.book(run)
    salary_lines = lines_on(booking.entry("Lön 2026-06"), "7210")
    assert len(salary_lines) == 1
    assert amount(salary_lines[0]["debit_amount"]) == 60000
    assert salary_lines[0]["dimensions"] == {"1": "KS01"}

    # A separate booking of a separate run (the TS emptied its ledger, or the resume lookup would refuse the first
    # booking's vouchers).
    booking.clear_calls()
    other_run = await insert_run(session, company, user.id, period_month=5)
    await booking.book(make_run([make_employee(employee_id="a"), make_employee(employee_id="b")], other_run))
    legacy_lines = lines_on(booking.entry("Lön 2026-06"), "7210")
    assert len(legacy_lines) == 1
    assert amount(legacy_lines[0]["debit_amount"]) == 60000
    assert "dimensions" not in legacy_lines[0]

  @pytest.mark.asyncio
  async def test_line_items_and_the_base_remainder_follow_the_employee_bag(self, booking: Booking) -> None:
    run = booking.run([make_employee(employee_id="a", gross_salary=32000, default_dimensions={"6": "P001"}, line_items=[item("overtime", 2000, "7281")])])
    # The TS's net 23 000 against gross 32 000 left the voucher 2 000 short; the real engine refuses that, so the net
    # carries the overtime. The asserted lines are the debit legs, unchanged.
    run["employees"][0]["net_salary"] = 25000
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    overtime = lines_on(salary, "7281")[0]
    assert amount(overtime["debit_amount"]) == 2000
    assert overtime["dimensions"] == {"6": "P001"}
    base = lines_on(salary, "7210")[0]
    assert amount(base["debit_amount"]) == 30000
    assert base["dimensions"] == {"6": "P001"}

  @pytest.mark.asyncio
  async def test_splits_avgifter_per_bag_with_a_single_aggregated_2731_liability(self, booking: Booking) -> None:
    # avgifter_basis None = legacy caller shape: the declared-avgifter split is skipped and 2731 takes the full
    # öre-exact liability.
    run = booking.run(
      [
        make_employee(employee_id="a", avgifter_amount=9426.505, avgifter_basis=None, default_dimensions={"1": "KS01"}),
        make_employee(employee_id="b", avgifter_amount=9426.505, avgifter_basis=None, default_dimensions={"1": "KS02"}),
      ]
    )
    await booking.book(run)
    avgifter = booking.entry("Arbetsgivaravgifter")

    expense = lines_on(avgifter, "7510")
    assert len(expense) == 2
    assert [line["dimensions"] for line in expense] == [{"1": "KS01"}, {"1": "KS02"}]
    liability = lines_on(avgifter, "2731")
    assert len(liability) == 1
    assert "dimensions" not in liability[0]
    # Balance by construction: 2731 carries the full sum of the ROUNDED debits, and no 3740 appears.
    assert liability[0]["credit_amount"] == sum(Decimal(line["debit_amount"]) for line in expense)
    assert lines_on(avgifter, "3740") == []
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_books_2731_in_whole_kronor_and_the_ore_remainder_on_3740(self, booking: Booking) -> None:
    # 51 158 kr gross at 31,42 % gives avgifter 16 073,8436 -> 16 073,84 booked cost; Skatteverket draws
    # trunc(51 158 x 31,42 %) = 16 073, so the 84 öre settle as öresutjämning.
    run = booking.run([make_employee(gross_salary=51158, tax_withheld=12268, net_salary=38890, avgifter_amount=16073.84, avgifter_basis=51158)])
    await booking.book(run)
    avgifter = booking.entry("Arbetsgivaravgifter")

    assert amount(lines_on(avgifter, "7510")[0]["debit_amount"]) == 16073.84
    assert amount(lines_on(avgifter, "2731")[0]["credit_amount"]) == 16073
    utjamning = lines_on(avgifter, "3740")
    assert len(utjamning) == 1
    assert amount(utjamning[0]["credit_amount"]) == 0.84
    assert amount(utjamning[0]["debit_amount"]) == 0
    assert "Öres- och kronutjämning" in utjamning[0]["line_description"]
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_books_the_declared_per_sats_amount_on_2731_kronor_of_utjamning_included(self, booking: Booking) -> None:
    # Two employees at 30 000,99 kr declare 30 000 each: SKV draws trunc(60 000 x 31,42 %) = 18 852 against an
    # öre-exact cost of 18 853,02, so 1,02 kr is utjämning.
    run = booking.run(
      [
        make_employee(employee_id="a", avgifter_amount=9426.51, avgifter_basis=30000.99),
        make_employee(employee_id="b", avgifter_amount=9426.51, avgifter_basis=30000.99),
      ]
    )
    await booking.book(run)
    avgifter = booking.entry("Arbetsgivaravgifter")

    assert amount(lines_on(avgifter, "2731")[0]["credit_amount"]) == 18852
    assert amount(lines_on(avgifter, "3740")[0]["credit_amount"]) == 1.02
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_falls_back_to_the_ore_exact_liability_when_unflagged_amounts_diverge_from_the_underlag(self, booking: Booking) -> None:
    run = booking.run([make_employee(avgifter_amount=25000.5, avgifter_basis=30000)])
    await booking.book(run)
    avgifter = booking.entry("Arbetsgivaravgifter")

    assert amount(lines_on(avgifter, "2731")[0]["credit_amount"]) == 25000.5
    assert lines_on(avgifter, "3740") == []
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_keeps_a_flagged_amount_override_on_2731_and_books_only_the_truncation_remainder_to_3740(self, booking: Booking) -> None:
    run = booking.run([make_employee(avgifter_amount=16075.9, avgifter_basis=51158, avgifter_amount_overridden=True)])
    await booking.book(run)
    avgifter = booking.entry("Arbetsgivaravgifter")

    assert amount(lines_on(avgifter, "2731")[0]["credit_amount"]) == 16075
    assert amount(lines_on(avgifter, "3740")[0]["credit_amount"]) == 0.9
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_mixes_an_overridden_employee_with_computed_colleagues_without_stranding_ore(self, booking: Booking) -> None:
    """FoU case: a downward override 7 855 next to a colleague's computed 16 073,84 -> 2731 = 23 928, 84 öre to 3740."""
    run = booking.run(
      [
        make_employee(employee_id="a", avgifter_amount=7855, avgifter_basis=51158, avgifter_amount_overridden=True),
        make_employee(employee_id="b", avgifter_amount=16073.84, avgifter_basis=51158),
      ]
    )
    await booking.book(run)
    avgifter = booking.entry("Arbetsgivaravgifter")

    assert amount(lines_on(avgifter, "2731")[0]["credit_amount"]) == 23928
    assert amount(lines_on(avgifter, "3740")[0]["credit_amount"]) == 0.84
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_emits_no_3740_line_when_the_avgifter_total_is_already_whole_kronor(self, booking: Booking) -> None:
    run = booking.run([make_employee(avgifter_amount=9426)])
    await booking.book(run)
    avgifter = booking.entry("Arbetsgivaravgifter")
    assert amount(lines_on(avgifter, "2731")[0]["credit_amount"]) == 9426
    assert lines_on(avgifter, "3740") == []
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_a_run_without_avgifter_builds_and_posts_no_avgifter_voucher(self, booking: Booking) -> None:
    """The engine refuses an all-zero voucher, so none is built."""
    run = booking.run([make_employee(employee_id="a", avgifter_amount=0, gross_salary=1000, tax_withheld=0, net_salary=1000)])
    assert build_salary_run_entry_lines(run, "Lön 2026-06", "1930")["avgifterLines"] == []

    result = await booking.book(run)

    assert [input_["description"] for input_ in booking.drafted] == ["Lön 2026-06"]
    assert result["avgifterEntry"] is None
    assert result["salaryEntry"]["id"] == (await booking.posted())[0]["id"]

  @pytest.mark.asyncio
  async def test_a_run_whose_only_amount_is_a_formansvarde_posts_just_its_avgifter_voucher(self, booking: Booking) -> None:
    """crm#1596: a board member whose only pay is a förmån. Nothing is paid, withheld or expensed, so there is no
    salary voucher; the engine refused the empty one as 0 = 0 and the avgifter were never booked."""
    run = booking.run(
      [
        make_employee(
          employment_type="board_member",
          gross_salary=0,
          tax_withheld=0,
          net_salary=0,
          avgifter_amount=93.95,
          avgifter_basis=299,
          line_items=[item("benefit_other", 299)],
        )
      ]
    )
    assert build_salary_run_entry_lines(run, "Lön 2026-06", "1930")["salaryLines"] == []

    result = await booking.book(run)

    assert [input_["description"] for input_ in booking.drafted] == ["Lön 2026-06: Arbetsgivaravgifter"]
    assert result["salaryEntry"] is None
    assert result["avgifterEntry"]["id"] == (await booking.posted())[0]["id"]
    avgifter = booking.entry("Arbetsgivaravgifter")
    assert sum(amount(line["debit_amount"]) for line in avgifter["lines"]) > 0
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_refuses_a_run_with_no_voucher_to_post_instead_of_booking_it_without_a_verifikat(self, booking: Booking) -> None:
    run = booking.run([make_employee(gross_salary=0, tax_withheld=0, net_salary=0, avgifter_amount=0, avgifter_basis=0)])
    with pytest.raises(SalaryEntriesError, match="inga rader att bokföra"):
      await booking.book(run)
    assert booking.drafted == []

  def test_opposite_signed_avgifter_buckets_that_net_to_zero_still_book_without_a_0_0_liability_line(self) -> None:
    run = make_run(
      [
        make_employee(employee_id="a", avgifter_amount=500, default_dimensions={"1": "KS01"}),
        make_employee(employee_id="b", avgifter_amount=-500, default_dimensions={"1": "KS02"}),
      ]
    )
    avgifter_lines = build_salary_run_entry_lines(run, "Lön 2026-06", "1930")["avgifterLines"]
    assert [(line["account_number"], amount(line["debit_amount"]), amount(line["credit_amount"])) for line in avgifter_lines] == [
      ("7510", 500, 0),
      ("7510", 0, 500),
    ]

  @pytest.mark.asyncio
  async def test_splits_vacation_accrual_and_its_avgifter_per_bag_liabilities_stay_aggregated(self, booking: Booking) -> None:
    run = booking.run(
      [
        make_employee(employee_id="a", vacation_accrual=3600, vacation_accrual_avgifter=1131.12, default_dimensions={"1": "KS01"}),
        make_employee(employee_id="b", vacation_accrual=3600, vacation_accrual_avgifter=1131.12, default_dimensions={"6": "P001"}),
      ]
    )
    await booking.book(run)
    vacation = booking.entry("Semesteravsättning")

    assert len(lines_on(vacation, "7290")) == 2
    assert [line["dimensions"] for line in lines_on(vacation, "7290")] == [{"1": "KS01"}, {"6": "P001"}]
    assert len(lines_on(vacation, "2920")) == 1
    assert "dimensions" not in lines_on(vacation, "2920")[0]
    assert amount(lines_on(vacation, "2920")[0]["credit_amount"]) == 7200
    assert len(lines_on(vacation, "7519")) == 2
    assert len(lines_on(vacation, "2940")) == 1
    assert amount(lines_on(vacation, "2940")[0]["credit_amount"]) == 2262.24
    assert_balanced(vacation)

  @pytest.mark.asyncio
  async def test_splits_pension_and_slp_per_bag_liabilities_stay_aggregated(self, booking: Booking) -> None:
    run = booking.run(
      [
        make_employee(employee_id="a", pension_contribution=2116, pension_slp=513.34, default_dimensions={"1": "KS01"}),
        make_employee(employee_id="b", pension_contribution=1058, pension_slp=256.67),
      ]
    )
    await booking.book(run)
    pension = booking.entry("Pensionsavsättning")

    pension_lines = lines_on(pension, "7410")
    assert len(pension_lines) == 2
    assert [line.get("dimensions") for line in pension_lines] == [{"1": "KS01"}, None]
    assert amount(lines_on(pension, "2740")[0]["credit_amount"]) == 3174
    assert "dimensions" not in lines_on(pension, "2740")[0]
    assert len(lines_on(pension, "7533")) == 2
    assert amount(lines_on(pension, "2514")[0]["credit_amount"]) == 770.01
    assert_balanced(pension)

  @pytest.mark.asyncio
  async def test_derives_pension_and_slp_from_gross_deduction_pension_line_items(self, booking: Booking) -> None:
    run = booking.run(
      [make_employee(employee_id="a", default_dimensions={"1": "KS01"}, line_items=[item("gross_deduction_pension", -2000, "7218", gross=True)])]
    )

    result = await booking.book(run)
    pension = booking.entry("Pensionsavsättning")

    assert result["pensionEntry"] is not None
    expense = lines_on(pension, "7410")
    assert len(expense) == 1
    assert amount(expense[0]["debit_amount"]) == 2116
    assert expense[0]["dimensions"] == {"1": "KS01"}
    assert amount(lines_on(pension, "2740")[0]["credit_amount"]) == 2116
    assert amount(lines_on(pension, "7533")[0]["debit_amount"]) == 513.34
    assert amount(lines_on(pension, "2514")[0]["credit_amount"]) == 513.34
    assert_balanced(pension)

  @pytest.mark.asyncio
  async def test_a_lonevaxling_run_without_a_frozen_slp_rate_is_refused_before_the_period_is_looked_up(self, booking: Booking) -> None:
    run = booking.run([make_employee(line_items=[item("gross_deduction_pension", -2000, "7218", gross=True)])])
    with pytest.raises(MissingSlpRateError, match="missing the SLP rate"):
      await booking.book({**run, "calculation_params": None, "payment_date": "1999-06-25"})
    assert booking.drafted == []

  @pytest.mark.asyncio
  async def test_rejects_an_invalid_bag_coerce_gate_rather_than_booking_junk_keys(self, booking: Booking) -> None:
    run = booking.run([make_employee(employee_id="a", default_dimensions={"0": "BAD"})])
    await booking.book(run)
    assert "dimensions" not in lines_on(booking.entry("Lön 2026-06"), "7210")[0]


class TestNegativeAvgifter:
  def test_books_a_negative_avgifter_month_as_7510_k_2731_d_instead_of_a_negative_debit(self) -> None:
    """Full-month unpaid leave plus a manual deduction pushes gross below zero; avgifter follow (-628,40). Built, not
    posted: the TS's salary voucher (gross -2 000 next to tax 7 000 and net 23 000) does not balance."""
    run = make_run([make_employee(employee_id="a", gross_salary=-2000, avgifter_amount=-628.4, avgifter_basis=None)])
    avgifter = {"lines": build_salary_run_entry_lines(run, "Lön 2026-06", "1930")["avgifterLines"]}

    expense = lines_on(avgifter, "7510")
    assert len(expense) == 1
    assert (amount(expense[0]["debit_amount"]), amount(expense[0]["credit_amount"])) == (0, 628.4)
    liability = lines_on(avgifter, "2731")
    assert len(liability) == 1
    assert (amount(liability[0]["debit_amount"]), amount(liability[0]["credit_amount"])) == (628.4, 0)
    for line in avgifter["lines"]:
      assert amount(line["debit_amount"]) >= 0
      assert amount(line["credit_amount"]) >= 0
    assert_balanced(avgifter)


def claim_line(value: float, account: str | None = "2820") -> dict[str, Any]:
  return item("expense_reimbursement", value, account)


class TestKostnadsersattning:
  @pytest.mark.asyncio
  async def test_debits_2820_for_an_utlagg_line_on_top_of_the_full_gross_and_keeps_the_entry_balanced(self, booking: Booking) -> None:
    run = booking.run([make_employee(net_salary=23000 + 1234.5, line_items=[item("monthly_salary", 30000, "7210"), claim_line(1234.5)])])
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    base = lines_on(salary, "7210")
    assert len(base) == 1
    assert amount(base[0]["debit_amount"]) == 30000
    claim = lines_on(salary, "2820")
    assert len(claim) == 1
    assert (amount(claim[0]["debit_amount"]), amount(claim[0]["credit_amount"])) == (1234.5, 0)
    assert claim[0]["line_description"] == "Lön 2026-06: Kortfristiga skulder till anställda"
    assert amount(lines_on(salary, "1930")[0]["credit_amount"]) == 24234.5
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_falls_back_to_2820_without_an_account_on_the_line_and_never_dimensions_the_liability_leg(self, booking: Booking) -> None:
    run = booking.run([make_employee(net_salary=23500, default_dimensions={"1": "KS01"}, line_items=[claim_line(500, None)])])
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    base = lines_on(salary, "7210")[0]
    assert amount(base["debit_amount"]) == 30000
    assert base["dimensions"] == {"1": "KS01"}
    assert amount(lines_on(salary, "2820")[0]["debit_amount"]) == 500
    assert "dimensions" not in lines_on(salary, "2820")[0]
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_books_skattefri_milersattning_on_7331_on_top_of_gross_following_the_employee_bag(self, booking: Booking) -> None:
    run = booking.run([make_employee(net_salary=23250, default_dimensions={"1": "KS01"}, line_items=[item("mileage_taxfree", 250, "7331")])])
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    # The base salary debit is NOT reduced by the reimbursement.
    assert amount(lines_on(salary, "7210")[0]["debit_amount"]) == 30000
    mileage = lines_on(salary, "7331")[0]
    assert amount(mileage["debit_amount"]) == 250
    assert mileage["dimensions"] == {"1": "KS01"}
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_books_utlandstraktamente_on_7323_on_top_of_gross_and_its_taxable_excess_on_7324_inside_gross(self, booking: Booking) -> None:
    """crm#1468: 3 days at a 600 kr normalbelopp tax-free, 200 kr above it taxable."""
    run = booking.run(
      [
        make_employee(
          gross_salary=30200,
          net_salary=30200 - 7000 + 1800,
          line_items=[item("monthly_salary", 30000, "7210"), item("traktamente_taxfree", 1800, "7323"), item("traktamente_taxable", 200, "7324")],
        )
      ]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")
    assert amount(lines_on(salary, "7210")[0]["debit_amount"]) == 30000
    [tax_free] = lines_on(salary, "7323")
    assert (amount(tax_free["debit_amount"]), tax_free["line_description"]) == (1800, "Lön 2026-06: Traktamenten skattefria, utlandet")
    [taxable] = lines_on(salary, "7324")
    assert (amount(taxable["debit_amount"]), taxable["line_description"]) == (200, "Lön 2026-06: Traktamenten skattepliktiga, utlandet")
    assert amount(lines_on(salary, "1930")[0]["credit_amount"]) == 25000
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_books_a_run_that_only_repays_utlagg_as_2820_d_1930_k(self, booking: Booking) -> None:
    run = booking.run([make_employee(gross_salary=0, tax_withheld=0, net_salary=800, avgifter_amount=0, avgifter_basis=0, line_items=[claim_line(800)])])
    result = await booking.book(run)
    salary = booking.entry("Lön 2026-06")

    assert [(line["account_number"], amount(line["debit_amount"]), amount(line["credit_amount"])) for line in salary["lines"]] == [
      ("2820", 800, 0),
      ("1930", 0, 800),
    ]
    # No avgifter anywhere: the utlägg run posts only its salary voucher.
    assert await booking.posted_descriptions() == ["Lön 2026-06"]
    assert result["avgifterEntry"] is None


def built_debit(lines: list[dict[str, Any]], account: str) -> float | None:
  return next((amount(line["debit_amount"]) for line in lines if line["account_number"] == account), None)


def built_credit(lines: list[dict[str, Any]], account: str) -> float | None:
  return next((amount(line["credit_amount"]) for line in lines if line["account_number"] == account), None)


def lines_difference(lines: list[dict[str, Any]]) -> Decimal:
  return sum((Decimal(line["debit_amount"]) - Decimal(line["credit_amount"]) for line in lines), Decimal(0))


class TestPayDerivedFromVacationDays:
  """#85: pay derived from the vacation days on the payslip."""

  def test_books_the_semesterlon_on_7285_and_takes_the_semesterloneavdrag_off_the_salary_account(self) -> None:
    # Procentregeln, 5 days: 40 000 - 9 523,80 + 11 520 = 41 996,20 kr gross. The first vacation row is the operator's
    # days, 0 kr.
    run = make_run(
      [
        make_employee(
          gross_salary=41996.2,
          tax_withheld=12000,
          net_salary=29996.2,
          line_items=[item("monthly_salary", 40000), item("vacation", 0), item("vacation", -9523.8, gross=True), item("vacation", 11520)],
        )
      ]
    )
    salary_lines = build_salary_run_entry_lines(run, "Lön 2026-07", "1930")["salaryLines"]
    assert built_debit(salary_lines, "7285") == 11520
    # 40 000 - 9 523,80: the days the semesterlön replaces leave the salary account.
    assert built_debit(salary_lines, "7210") == 30476.2
    assert lines_difference(salary_lines) == 0

  def test_books_a_sammaloneregeln_semestertillagg_on_7285_next_to_the_full_salary_on_7210(self) -> None:
    run = make_run([make_employee(gross_salary=40860, tax_withheld=12000, net_salary=28860, line_items=[item("monthly_salary", 40000), item("vacation", 860)])])
    salary_lines = build_salary_run_entry_lines(run, "Lön 2026-07", "1930")["salaryLines"]
    assert built_debit(salary_lines, "7285") == 860
    assert built_debit(salary_lines, "7210") == 40000


BENEFIT_CAR = item("benefit_car", 7049, "7385")


class TestOneLineBuilder:
  def test_skips_formansvarden_and_keeps_the_salary_lines_balanced(self) -> None:
    run = make_run([make_employee(line_items=[item("base_salary", 30000, "7210"), BENEFIT_CAR])])
    salary_lines = build_salary_run_entry_lines(run, "Lön 2026-06", "1930")["salaryLines"]
    # The bilförmån raises the tax base, not the cost: no 7385 line.
    assert not any(line["account_number"] == "7385" for line in salary_lines)
    assert amount(next(line for line in salary_lines if line["account_number"] == "7210")["debit_amount"]) == 30000
    debit = sum(Decimal(line["debit_amount"]) for line in salary_lines)
    credit = sum(Decimal(line["credit_amount"]) for line in salary_lines)
    assert debit - credit == 0

  @pytest.mark.parametrize("item_type", BENEFIT_ITEM_TYPES)
  def test_a_benefit_books_no_line_of_its_own_the_voucher_balances_and_the_avgifter_carry_it(self, item_type: str) -> None:
    """crm#1354: a förmånsvärde is no cost and no payment. It reaches the books through the tax withheld and the
    avgifter, which the calculation took on cash pay plus the benefit: 31 116 x 31,42 % = 9 776,65."""
    run = make_run(
      [
        make_employee(
          gross_salary=30000,
          tax_withheld=7300,
          net_salary=22700,
          avgifter_basis=31116,
          avgifter_amount=9776.65,
          # An old account on the row changes nothing: the benefit still books no line.
          line_items=[item("monthly_salary", 30000), item(item_type, 1116, "7385")],
        )
      ]
    )
    built = build_salary_run_entry_lines(run, "Lön 2026-06", "1930")
    salary_lines, avgifter_lines = built["salaryLines"], built["avgifterLines"]

    assert [line for line in salary_lines if line["account_number"].startswith("73")] == []
    assert built_debit(salary_lines, "7210") == 30000
    assert built_credit(salary_lines, "2710") == 7300
    assert built_credit(salary_lines, "1930") == 22700
    assert lines_difference(salary_lines) == 0
    assert built_debit(avgifter_lines, "7510") == 9776.65
    assert lines_difference(avgifter_lines) == 0

  @pytest.mark.asyncio
  async def test_books_exactly_the_lines_the_builder_returns(self, booking: Booking) -> None:
    """So a preview built from it cannot diverge."""
    run = booking.run([make_employee(line_items=[BENEFIT_CAR], vacation_accrual=1200, vacation_accrual_avgifter=377.04)])
    built = build_salary_run_entry_lines(run, "Lön 2026-06", "1930")
    await booking.book(run)
    assert [input_["lines"] for input_ in booking.drafted] == [built["salaryLines"], built["avgifterLines"], built["vacationLines"]]
    assert built["pensionLines"] == []

  def test_maps_roster_rows_once(self) -> None:
    """Tax override moves tax and net, dimensions follow, F-skatt ignores avgifter overrides."""
    run_row = {
      "id": "run-1",
      "period_year": 2026,
      "period_month": 6,
      "payment_date": "2026-06-25",
      "voucher_series": "L",
      "total_gross": 0,
      "total_tax": 0,
      "total_net": 0,
      "total_avgifter": 0,
      "total_vacation_accrual": 0,
      "calculation_params": {"slpRate": 0.2426},
    }
    roster_row = {
      "employee_id": "emp-1",
      "gross_salary": 30000,
      "tax_withheld": 7000,
      "tax_withheld_override": 6000,
      "net_salary": 23000,
      "avgifter_amount": 9426,
      "avgifter_amount_override": 9000,
      "avgifter_basis": 30000,
      "avgifter_rate": 0.3142,
      "avgifter_category": "standard",
      "vacation_accrual": 0,
      "vacation_accrual_avgifter": 0,
      "employee": {"employment_type": "company_owner", "default_dimensions": {"1": "HQ"}, "f_skatt_status": None},
      "line_items": [BENEFIT_CAR],
    }
    run = salary_run_data_from_rows(
      run_row,
      [
        roster_row,
        {
          **roster_row,
          "employee_id": "emp-2",
          "tax_withheld_override": None,
          "avgifter_amount": 100,
          "avgifter_amount_override": 0,
          "employee": {"employment_type": "employee", "default_dimensions": None, "f_skatt_status": "f_skatt"},
          "line_items": [],
        },
      ],
    )
    assert run["calculation_params"] == {"slpRate": 0.2426}
    first, second = run["employees"]
    assert {k: first[k] for k in ("employment_type", "tax_withheld", "net_salary", "avgifter_amount", "avgifter_basis", "avgifter_amount_overridden")} == {
      "employment_type": "company_owner",
      "tax_withheld": 6000,
      "net_salary": 24000,
      "avgifter_amount": 9000,
      "avgifter_basis": 30000,
      "avgifter_amount_overridden": True,
    }
    assert first["default_dimensions"] == {"1": "HQ"}
    assert first["line_items"] == [BENEFIT_CAR]
    assert {k: second[k] for k in ("employment_type", "tax_withheld", "net_salary", "avgifter_amount", "avgifter_basis", "avgifter_amount_overridden")} == {
      "employment_type": "employee",
      "tax_withheld": 7000,
      "net_salary": 23000,
      "avgifter_amount": 100,
      "avgifter_basis": 0,
      "avgifter_amount_overridden": False,
    }
    assert second["default_dimensions"] is None


class TestAccountsTheRunPostsToAreActivatedFirst:
  """The head's 'accounts the run posts to are activated first' cases, on a company with an empty chart."""

  async def chart(self, booking: Booking) -> dict[str, bool]:
    result = await booking.session.execute(text("SELECT account_number, is_active FROM chart_of_accounts WHERE company_id = :c"), {"c": booking.company})
    return {row.account_number: row.is_active for row in result}

  def bonus_on(self, booking: Booking, account: str) -> dict[str, Any]:
    return booking.run([make_employee(gross_salary=35000, tax_withheld=8000, net_salary=27000, line_items=[item("bonus", 5000, account)])])

  @pytest.mark.asyncio
  async def test_reactivates_a_deactivated_7010_and_7210_and_posts_the_run(self, booking: Booking) -> None:
    for number in ("7010", "7210"):
      await booking.add_chart_account(number, "Löner", "expense", "debit", active=False)
    await booking.book(self.bonus_on(booking, "7010"))
    chart = await self.chart(booking)
    assert (chart["7010"], chart["7210"]) == (True, True)
    salary = booking.entry("Lön 2026-06")
    assert amount(lines_on(salary, "7010")[0]["debit_amount"]) == 5000
    assert len(lines_on(salary, "7210")) == 1
    assert_balanced(salary)
    assert "Lön 2026-06" in await booking.posted_descriptions()

  @pytest.mark.asyncio
  async def test_creates_a_standard_bas_account_the_chart_lacks(self, booking: Booking) -> None:
    assert "2940" not in await self.chart(booking)
    await booking.book(booking.run([make_employee(vacation_accrual=3600, vacation_accrual_avgifter=1131.12)]))
    assert (await self.chart(booking))["2940"] is True

  @pytest.mark.asyncio
  async def test_activates_exactly_the_accounts_the_built_lines_post_to(self, booking: Booking) -> None:
    """No vacation accrual and no pension: 2940 and 7410 post nothing, and an arbetare books 7010, not 7210."""
    before = set(await self.chart(booking))
    await booking.book(booking.run([make_employee(personnel_category="arbetare")]))
    booked = {line["account_number"] for input_ in booking.drafted for line in input_["lines"]}
    assert set(await self.chart(booking)) - before == booked - before
    assert "7010" in booked
    assert not booked & {"2940", "7210", "7410"}

  @pytest.mark.asyncio
  async def test_refuses_a_line_account_that_is_neither_in_the_chart_nor_in_bas_drafting_nothing(self, booking: Booking) -> None:
    with pytest.raises(AccountsNotInChartError) as refused:
      await booking.book(self.bonus_on(booking, "7777"))
    assert (refused.value.code, refused.value.accountNumbers) == ("ACCOUNTS_NOT_IN_CHART", ["7777"])
    assert "7777" not in await self.chart(booking)
    assert booking.drafted == []
    assert await booking.posted() == []


class TestNetPayOnTheCompanysOwnBankAccount:
  """Issue #3097: the net pay left the company's real bank account (1931, the primary) while the verifikat credited
  1930, so the bank row could never be matched."""

  async def chart(self, booking: Booking) -> set[str]:
    result = await booking.session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c"), {"c": booking.company})
    return set(result.scalars())

  @pytest.mark.asyncio
  async def test_credits_the_net_pay_on_the_primary_cash_account_when_it_is_not_1930(self, booking: Booking) -> None:
    await booking.add_chart_account("1931", "Företagskonto 2", "asset", "debit")
    await booking.session.execute(text("UPDATE cash_accounts SET ledger_account = '1931' WHERE company_id = :c"), {"c": booking.company})
    await booking.book(booking.run([make_employee()]))
    salary = booking.entry("Lön 2026-06")

    bank = lines_on(salary, "1931")
    assert len(bank) == 1
    assert (amount(bank[0]["debit_amount"]), amount(bank[0]["credit_amount"])) == (0, 23000)
    assert bank[0]["line_description"] == "Lön 2026-06: Nettolön"
    assert lines_on(salary, "1930") == []
    assert_balanced(salary)
    # The chart check covers the account actually booked, not a constant 1930.
    chart = await self.chart(booking)
    assert "1931" in chart
    assert "1930" not in chart
    # No other entry of the run touches a bank account.
    for input_ in booking.drafted:
      if input_["description"] == "Lön 2026-06":
        continue
      assert not any(line["account_number"].startswith("19") for line in input_["lines"])

  @pytest.mark.asyncio
  async def test_never_credits_a_disabled_1930_the_only_enabled_sek_account_carries_the_net_pay(self, booking: Booking) -> None:
    # 1930 under "Avstängda bankkonton" and still flagged primary, the PSD2 account on 1931 enabled.
    await booking.session.execute(text("UPDATE cash_accounts SET enabled = false WHERE company_id = :c"), {"c": booking.company})
    await booking.add_chart_account("1931", "Företagskonto 2", "asset", "debit")
    await booking.add_cash_account("1931")
    await booking.book(booking.run([make_employee()]))
    salary = booking.entry("Lön 2026-06")
    assert amount(lines_on(salary, "1931")[0]["credit_amount"]) == 23000
    assert lines_on(salary, "1930") == []

  @pytest.mark.asyncio
  async def test_keeps_1930_for_a_legacy_company_with_no_cash_accounts_at_all(self, booking: Booking) -> None:
    await booking.session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": booking.company})
    await booking.book(booking.run([make_employee()]))
    assert amount(lines_on(booking.entry("Lön 2026-06"), "1930")[0]["credit_amount"]) == 23000

  def test_the_builder_books_the_net_pay_on_whatever_account_the_caller_resolved(self) -> None:
    salary_lines = build_salary_run_entry_lines(make_run([make_employee()]), "Lön 2026-06", "1931")["salaryLines"]
    bank = [line for line in salary_lines if line["account_number"].startswith("19")]
    assert [(line["account_number"], amount(line["debit_amount"]), amount(line["credit_amount"])) for line in bank] == [("1931", 0, 23000)]


def three_voucher_employees() -> list[dict[str, Any]]:
  """Salary + avgifter + vacation: three vouchers, so "partway" has a middle."""
  return [make_employee(vacation_accrual=1200, vacation_accrual_avgifter=377.04)]


ALL_THREE = ["Lön 2026-06", "Lön 2026-06: Arbetsgivaravgifter", "Lön 2026-06: Semesteravsättning"]


class TestAllVouchersOrNone:
  @pytest.mark.asyncio
  async def test_drafts_every_voucher_before_committing_the_first_then_posts_each_once(self, booking: Booking) -> None:
    result = await booking.book(booking.run(three_voucher_employees()))

    assert booking.calls == ["draft", "draft", "draft", "commit", "commit", "commit"]
    posted = await booking.posted()
    assert [row["description"] for row in posted] == ALL_THREE
    assert result["salaryEntry"]["id"] == posted[0]["id"]
    assert result["avgifterEntry"]["id"] == posted[1]["id"]
    assert result["vacationEntry"]["id"] == posted[2]["id"]
    assert result["pensionEntry"] is None
    assert booking.cancelled == []

  @pytest.mark.parametrize(
    "account",
    [
      pytest.param("7510", id="7510, the avgifter voucher (a P&L account the employee bag should tag)"),
      pytest.param("2731", id="2731, a balance account salary never tags"),
      pytest.param("2920", id="2920, the vacation liability of the third voucher"),
    ],
  )
  @pytest.mark.asyncio
  async def test_a_required_dimension_refuses_the_run_before_any_voucher_is_drafted_or_posted(self, booking: Booking, account: str) -> None:
    await booking.require_project_on(account)

    with pytest.raises(MandatoryDimensionMissingError):
      await booking.book(booking.run(three_voucher_employees()))

    assert booking.drafted == []
    assert booking.commits == 0
    assert await booking.posted() == []

  @pytest.mark.asyncio
  async def test_names_every_missing_value_of_the_whole_run_in_one_refusal(self, booking: Booking) -> None:
    await booking.require_project_on("7210", "7510")

    with pytest.raises(MandatoryDimensionMissingError) as refused:
      await booking.book(booking.run(three_voucher_employees()))

    assert sorted(v["account_number"] for v in refused.value.violations) == ["7210", "7510"]

  @pytest.mark.asyncio
  async def test_an_engine_refusal_of_voucher_2_at_draft_time_posts_nothing_and_cancels_voucher_1s_draft(self, booking: Booking) -> None:
    # Stands in for every draft-time check of the engine: an archived dimension value, a deactivated account, an
    # unbalanced voucher.
    booking.fail_draft = lambda input_: input_["description"].endswith("Arbetsgivaravgifter")

    with pytest.raises(RuntimeError, match="draft refused"):
      await booking.book(booking.run(three_voucher_employees()))

    assert booking.commits == 0
    assert await booking.posted() == []
    assert booking.cancelled == [booking.draft_ids[0]]

  @pytest.mark.asyncio
  async def test_a_commit_failure_after_voucher_1_cancels_the_remaining_drafts_the_retry_posts_only_what_is_missing(self, booking: Booking) -> None:
    booking.fail_commit = lambda input_: input_["description"].endswith("Arbetsgivaravgifter")
    with pytest.raises(RuntimeError, match="commit failed"):
      await booking.book(booking.run(three_voucher_employees()))

    # The interrupted state: voucher 1 is in the ledger, the rest are not.
    assert await booking.posted_descriptions() == ["Lön 2026-06"]
    assert len(booking.cancelled) == 2
    first_salary_id = (await booking.posted())[0]["id"]

    booking.clear_calls()
    booking.fail_commit = None
    retry = await booking.book(booking.run(three_voucher_employees()))

    # Voucher 1 is adopted, not posted again: one voucher per slot.
    posted = await booking.posted()
    assert [row["description"] for row in posted] == ALL_THREE
    assert [input_["description"] for input_ in booking.drafted] == ALL_THREE[1:]
    assert retry["salaryEntry"]["id"] == first_salary_id
    assert retry["avgifterEntry"]["id"] == posted[1]["id"]
    assert retry["vacationEntry"]["id"] == posted[2]["id"]

  @pytest.mark.asyncio
  async def test_a_retry_after_every_voucher_posted_adopts_them_all_and_posts_nothing(self, booking: Booking) -> None:
    """The run flip failed after the vouchers posted."""
    first = await booking.book(booking.run(three_voucher_employees()))
    booking.clear_calls()

    again = await booking.book(booking.run(three_voucher_employees()))

    assert booking.drafted == []
    assert booking.commits == 0
    assert len(await booking.posted()) == 3
    slots = ("salaryEntry", "avgifterEntry", "vacationEntry")
    assert [str(again[s]["id"]) for s in slots] == [str(first[s]["id"]) for s in slots]

  @pytest.mark.asyncio
  async def test_refuses_by_voucher_number_a_posted_voucher_of_the_run_that_this_booking_would_not_post(self, booking: Booking) -> None:
    # Booked before the run changed: different amounts than the run now.
    stale = await booking.seed_posted(
      [
        {"account_number": "7210", "debit_amount": 29000, "credit_amount": 0},
        {"account_number": "2710", "debit_amount": 0, "credit_amount": 7000},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 22000},
      ],
      voucher_number=7,
    )

    with pytest.raises(SalaryRunPartiallyBookedError) as refused:
      await booking.book(booking.run(three_voucher_employees()))

    assert refused.value.details == {"voucher_numbers": ["L7"], "entry_ids": [str(stale)]}
    assert "(L7)" in str(refused.value)
    assert booking.drafted == []
    assert booking.commits == 0

  @pytest.mark.asyncio
  async def test_never_adopts_a_voucher_with_the_right_lines_on_another_date(self, booking: Booking) -> None:
    run = booking.run(three_voucher_employees())
    built = build_salary_run_entry_lines(run, "Lön 2026-06", "1930")
    await booking.seed_posted(built["salaryLines"], voucher_number=3, entry_date="2026-06-24")

    with pytest.raises(SalaryRunPartiallyBookedError):
      await booking.book(run)
    assert booking.commits == 0

  @pytest.mark.asyncio
  async def test_a_duplicate_left_by_the_old_retry_is_named_the_first_copy_is_the_one_kept(self, booking: Booking) -> None:
    run = booking.run(three_voucher_employees())
    built = build_salary_run_entry_lines(run, "Lön 2026-06", "1930")
    for voucher_number in (3, 4):
      await booking.seed_posted(built["salaryLines"], voucher_number=voucher_number)

    with pytest.raises(SalaryRunPartiallyBookedError) as refused:
      await booking.book(run)

    assert refused.value.details["voucher_numbers"] == ["L4"]
    assert booking.commits == 0

  @pytest.mark.asyncio
  # The user's own storno of a salary verifikat runs salary's reversal check since bookkeeping.delta.20.
  @pytest.mark.needs_stub("api.salary.run_verifikat_reversal.assert_salary_run_verifikat_reversible")
  async def test_ignores_a_voucher_the_user_already_reversed_and_books_the_run_in_full(self, booking: Booking) -> None:
    run = booking.run(three_voucher_employees())
    # L90, not the TS's L3: the real commits number this run's vouchers L1-L3.
    reversed_id = await booking.seed_posted(
      [{"account_number": "7210", "debit_amount": 1, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 1}],
      voucher_number=90,
    )
    await engine.reverse_entry(booking.session, booking.company, booking.user.id, str(reversed_id))

    await booking.book(run)

    assert booking.commits == 3
    assert await booking.posted_descriptions() == ALL_THREE

  @pytest.mark.asyncio
  async def test_a_run_without_avgifter_books_its_other_vouchers_and_a_retry_treats_the_avgifter_voucher_as_absent(self, booking: Booking) -> None:
    """F-skatt-only style run: pay and a vacation accrual, no avgifter at all."""

    def run() -> dict[str, Any]:
      return booking.run([make_employee(avgifter_amount=0, avgifter_basis=0, vacation_accrual=1200, vacation_accrual_avgifter=0)])

    booking.fail_commit = lambda input_: input_["description"].endswith("Semesteravsättning")
    with pytest.raises(RuntimeError, match="commit failed"):
      await booking.book(run())
    assert await booking.posted_descriptions() == ["Lön 2026-06"]

    booking.fail_commit = None
    booking.clear_calls()
    retry = await booking.book(run())

    assert [input_["description"] for input_ in booking.drafted] == ["Lön 2026-06: Semesteravsättning"]
    posted = await booking.posted()
    assert [row["description"] for row in posted] == ["Lön 2026-06", "Lön 2026-06: Semesteravsättning"]
    assert retry["avgifterEntry"] is None
    assert retry["vacationEntry"]["id"] == posted[1]["id"]

  @pytest.mark.asyncio
  async def test_fails_closed_when_the_lookup_of_already_posted_vouchers_fails_nothing_is_posted(self, booking: Booking) -> None:
    await rename_table(booking.session, "journal_entries")

    with pytest.raises(SalaryEntriesError, match="Kunde inte kontrollera lönekörningens tidigare bokförda verifikationer"):
      await booking.book(booking.run(three_voucher_employees()))

    assert booking.drafted == []
    assert booking.commits == 0


def text_row() -> dict[str, Any]:
  return item("text", 0)


class TestTextRowsBookNothing:
  """Text rows are words on the payslip, amount 0, no account, every flag false: they never reach the booking."""

  # 42 000 Grundlön + 5 000 bonus, a 3 000 löneväxling, a 450 union fee.
  money_rows = (
    item("monthly_salary", 42000),
    item("bonus", 5000),
    item("gross_deduction_pension", -3000, "7412", gross=True),
    item("net_deduction_union", -450, net=True),
  )

  def employees(self, line_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
      make_employee(
        gross_salary=44000,
        tax_withheld=11000,
        net_salary=32550,
        avgifter_basis=44000,
        avgifter_amount=13824.8,
        vacation_accrual=4800,
        vacation_accrual_avgifter=1508.16,
        default_dimensions={"1": "KS01"},
        line_items=line_items,
      )
    ]

  def built(self, line_items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    return build_salary_run_entry_lines(make_run(self.employees(line_items)), "Lön 2026-06", "1930")

  async def book_twice(
    self, booking: Booking, with_text: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
  ) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]], list[str]]:
    """The money rows booked as one run, then `with_text` as another: each booking's voucher inputs and the accounts it
    asked the chart for."""
    asked: list[str] = []
    real = salary_entries.activate_accounts

    async def activate_accounts(context: Any, accounts: list[str], *args: Any, **kwargs: Any) -> Any:
      asked.extend(accounts)
      return await real(context, accounts, *args, **kwargs)

    monkeypatch.setattr(salary_entries, "activate_accounts", activate_accounts)
    await booking.book(booking.run(self.employees(list(self.money_rows))))
    plain, plain_accounts = list(booking.drafted), list(asked)
    booking.clear_calls()
    asked.clear()
    other_run = await insert_run(booking.session, booking.company, booking.user.id, period_month=5)
    await booking.book(make_run(self.employees(with_text), other_run))
    return plain, plain_accounts, list(booking.drafted), asked

  def test_builds_the_same_journal_lines_with_and_without_text_rows_on_the_payslip(self) -> None:
    plain = self.built(list(self.money_rows))
    assert self.built([text_row(), *self.money_rows[:2], text_row(), *self.money_rows[2:]]) == plain
    # The comparison is not vacuous: every voucher has lines.
    assert all(plain[key] for key in ("salaryLines", "avgifterLines", "vacationLines", "pensionLines"))

  @pytest.mark.asyncio
  async def test_posts_identical_balanced_vouchers_and_never_a_line_with_neither_a_debit_nor_a_credit(
    self, booking: Booking, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    plain, _, with_text, _ = await self.book_twice(booking, [*self.money_rows, text_row(), text_row()], monkeypatch)

    assert [input_["lines"] for input_ in with_text] == [input_["lines"] for input_ in plain]
    assert len(with_text) == 4
    for input_ in with_text:
      assert_balanced(input_)
      for line in input_["lines"]:
        assert amount(line["debit_amount"]) != 0 or amount(line["credit_amount"]) != 0, f"{line['account_number']} has a 0,00 line"
        assert re.fullmatch(r"\d{4}", line["account_number"])

  def test_books_a_run_whose_only_rows_are_text_rows_like_a_run_with_no_rows_at_all(self) -> None:
    text_only = self.built([text_row(), text_row()])
    assert text_only == self.built([])
    assert all(amount(line["debit_amount"]) > 0 or amount(line["credit_amount"]) > 0 for lines in text_only.values() for line in lines)

  def test_posts_no_line_for_an_expense_bucket_whose_rows_cancel_to_0_kr(self) -> None:
    """In floating point 0.1 + 0.2 - 0.3 is 5.55e-17, not 0: judged on the unrounded sum the bucket posted a 0,00
    debit on 7699."""
    run = make_run([make_employee(line_items=[item("correction", value, "7699") for value in (0.1, 0.2, -0.3)])])
    salary_lines = build_salary_run_entry_lines(run, "Lön 2026-06", "1930")["salaryLines"]

    assert built_debit(salary_lines, "7699") is None
    assert all(amount(line["debit_amount"]) > 0 or amount(line["credit_amount"]) > 0 for line in salary_lines)
    # The base remainder still carries the whole gross.
    assert built_debit(salary_lines, "7210") == 30000
    assert abs(lines_difference(salary_lines)) < Decimal("0.005")

  @pytest.mark.asyncio
  async def test_activates_the_same_accounts_with_and_without_text_rows_and_never_asks_for_an_empty_account(
    self, booking: Booking, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    _, plain_accounts, _, text_accounts = await self.book_twice(booking, [text_row(), *self.money_rows, text_row()], monkeypatch)

    assert sorted(text_accounts) == sorted(plain_accounts)
    assert text_accounts
    assert all(re.fullmatch(r"\d{4}", account) for account in text_accounts)


class TestWageAccountsPerEmployee:
  """A payslip line's account is an override only; without one the line books on the account resolved for the employee
  (owner, board member, arbetare or tjänsteman), and the vacation accrual's förändring account follows the category."""

  @pytest.mark.asyncio
  async def test_books_an_owners_hourly_pay_on_7220_not_7210(self, booking: Booking) -> None:
    await booking.book(booking.run([make_employee(employment_type="company_owner", line_items=[item("hourly_salary", 30000)])]))
    salary = booking.entry("Lön 2026-06")
    assert amount(lines_on(salary, "7220")[0]["debit_amount"]) == 30000
    assert lines_on(salary, "7210") == []
    assert_balanced(salary)

  @pytest.mark.asyncio
  async def test_books_arbetare_on_7010_their_vacation_pay_on_7082_and_their_accrual_on_7090(self, booking: Booking) -> None:
    run = booking.run(
      [
        make_employee(
          personnel_category="arbetare",
          gross_salary=32000,
          net_salary=25000,
          vacation_accrual=3840,
          vacation_accrual_avgifter=1206.53,
          line_items=[item("monthly_salary", 30000), item("vacation", 2000)],
        )
      ]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")
    assert amount(lines_on(salary, "7010")[0]["debit_amount"]) == 30000
    assert amount(lines_on(salary, "7082")[0]["debit_amount"]) == 2000
    assert lines_on(salary, "7210") == []
    assert_balanced(salary)
    vacation = booking.entry("Semesteravsättning")
    assert amount(lines_on(vacation, "7090")[0]["debit_amount"]) == 3840
    assert lines_on(vacation, "7290") == []
    assert amount(lines_on(vacation, "2920")[0]["credit_amount"]) == 3840
    assert_balanced(vacation)

  @pytest.mark.asyncio
  async def test_splits_a_mixed_roster_per_series_and_keeps_one_2920_credit(self, booking: Booking) -> None:
    run = booking.run(
      [
        make_employee(employee_id="e-arb", personnel_category="arbetare", vacation_accrual=3600),
        make_employee(employee_id="e-tj", personnel_category="tjansteman", vacation_accrual=4800),
        make_employee(employee_id="e-own", employment_type="company_owner", personnel_category="arbetare", vacation_accrual=1200),
      ]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")
    # make_employee carries no lines: the whole gross is the base remainder.
    assert [amount(lines_on(salary, account)[0]["debit_amount"]) for account in ("7010", "7210", "7220")] == [30000, 30000, 30000]
    assert_balanced(salary)
    vacation = booking.entry("Semesteravsättning")
    assert amount(lines_on(vacation, "7090")[0]["debit_amount"]) == 3600
    # The owner's accrual books with the tjänstemän: the category is ignored.
    assert amount(lines_on(vacation, "7290")[0]["debit_amount"]) == 6000
    assert [amount(line["credit_amount"]) for line in lines_on(vacation, "2920")] == [9600]
    assert_balanced(vacation)

  @pytest.mark.asyncio
  async def test_lets_an_explicit_line_account_win_over_the_resolved_default(self, booking: Booking) -> None:
    run = booking.run(
      [
        make_employee(
          personnel_category="arbetare", gross_salary=35000, net_salary=28000, line_items=[item("monthly_salary", 30000), item("bonus", 5000, "7210")]
        )
      ]
    )
    await booking.book(run)
    salary = booking.entry("Lön 2026-06")
    assert amount(lines_on(salary, "7010")[0]["debit_amount"]) == 30000
    assert amount(lines_on(salary, "7210")[0]["debit_amount"]) == 5000
    assert_balanced(salary)


class TestRegionaltStodAvdrag:
  """PH 208: the FK476 avdrag, frozen on the run by salary_regional_support."""

  def regional(self, booking: Booking, employees: list[dict[str, Any]]) -> dict[str, Any]:
    return {**booking.run(employees), "calculation_params": {"slpRate": 0.2426, "avgifterTotal": 0.3142, "salary_regional_support": True}}

  def amounts(self, entry: dict[str, Any], account: str) -> list[tuple[float, float]]:
    return [(amount(line["debit_amount"]), amount(line["credit_amount"])) for line in lines_on(entry, account)]

  @pytest.mark.asyncio
  async def test_credits_the_fk476_avdrag_on_7510_and_books_2731_at_the_fk487_the_agi_files(self, booking: Booking) -> None:
    # 30 000 x 31,42 % = 9 426; avdrag 10 % of 30 000 = 3 000.
    await booking.book(self.regional(booking, [make_employee()]))
    avgifter = booking.entry("Arbetsgivaravgifter")
    assert self.amounts(avgifter, "7510") == [(9426, 0), (0, 3000)]
    assert lines_on(avgifter, "7510")[1]["line_description"] == "Lön 2026-06: Avdrag regionalt stöd"
    assert self.amounts(avgifter, "2731") == [(0, 6426)]
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_caps_the_avdrag_at_7_100_kr_and_keeps_the_ore_utjamning_on_3740(self, booking: Booking) -> None:
    # 4 x 30 000,99: exact avgift 4 x 9 426,31 = 37 705,24, declared trunc(120 000 x 0,3142) = 37 704; 10 % of
    # 120 000 = 12 000, capped.
    employees = [make_employee(employee_id=eid, gross_salary=30000.99, net_salary=23000.99, avgifter_basis=30000.99, avgifter_amount=9426.31) for eid in "abcd"]
    await booking.book(self.regional(booking, employees))
    avgifter = booking.entry("Arbetsgivaravgifter")
    assert (0, 7100) in self.amounts(avgifter, "7510")
    assert self.amounts(avgifter, "2731") == [(0, 37704 - 7100)]
    assert self.amounts(avgifter, "3740") == [(0, 1.24)]
    assert_balanced(avgifter)

  @pytest.mark.asyncio
  async def test_books_no_avdrag_without_the_snapshot_flag_or_on_rows_that_form_no_underlag(self, booking: Booking) -> None:
    await booking.book(booking.run([make_employee()]))
    avgifter = booking.entry("Arbetsgivaravgifter")
    assert len(lines_on(avgifter, "7510")) == 1
    assert self.amounts(avgifter, "2731") == [(0, 9426)]

    booking.clear_calls()
    # 67+ at the start of the year: only ålderspensionsavgift, no avdrag.
    pensioner = make_employee(avgifter_rate=0.1021, avgifter_amount=3063, avgifter_category="reduced_65plus")
    other_run = await insert_run(booking.session, booking.company, booking.user.id, period_month=5)
    await booking.book({**self.regional(booking, [pensioner]), "id": str(other_run)})
    avgifter = booking.entry("Arbetsgivaravgifter")
    assert len(lines_on(avgifter, "7510")) == 1
    assert self.amounts(avgifter, "2731") == [(0, 3063)]


def remeasure_line(account: str, debit: str, credit: str, description: str) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": Decimal(debit), "credit_amount": Decimal(credit), "line_description": description}


REMEASURE_LINES = [
  remeasure_line("7290", "2500", "0", "Semesterlöneskuld, förändring"),
  remeasure_line("2920", "0", "2500", "Semesterlöneskuld, förändring"),
  remeasure_line("7519", "785.5", "0", "Sociala avgifter på semesterlöneskuld, förändring"),
  remeasure_line("2940", "0", "785.5", "Sociala avgifter på semesterlöneskuld, förändring"),
]
REMEASURE_REPORT = {
  "as_of_date": "2026-06-25",
  "basis": "calendar",
  "day_value_policy": "daily_divisor",
  "settlement_year": 2026,
  "booked_2920": 10000,
  "booked_2940": 3142,
  "computed_liability": 12500,
  "computed_avgifter": 3927.5,
  "difference_2920": 2500,
  "difference_2940": 785.5,
  "rows": [],
}
REMEASURE_DESCRIPTION = "Lön 2026-06: Semesterlöneskuld"


def remeasure_plan(lines: list[dict[str, Any]]) -> dict[str, Any]:
  return {"ok": True, "data": {**REMEASURE_REPORT, "lines": lines}}


class TestRemeasureMethod:
  """The booking under 'remeasure' (semesterlöneskuld at its computed value): the plan (salary.api.13) is faked as in the
  TS, the stored underlag is the real vacation_liability_remeasurements row."""

  def employees(self) -> list[dict[str, Any]]:
    return [make_employee(vacation_accrual=1200, vacation_accrual_avgifter=377.04)]

  def remeasure_run(self, booking: Booking) -> dict[str, Any]:
    return {**booking.run(self.employees()), "calculation_params": {"slpRate": 0.2426, "salary_vacation_liability_method": "remeasure"}}

  def fake_plan(self, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> list[tuple[str, str | None]]:
    asked: list[tuple[str, str | None]] = []

    async def plan(_session: Any, _company: Any, as_of: str, *, in_flight_run_id: str | None = None) -> dict[str, Any]:
      asked.append((as_of, in_flight_run_id))
      return answer

    monkeypatch.setattr(salary_entries, "plan_vacation_liability_remeasure", plan)
    return asked

  async def underlag(self, booking: Booking) -> list[dict[str, Any]]:
    result = await booking.session.execute(
      text("""
        SELECT as_of_date::text, kind, salary_run_id::text, journal_entry_id::text, report
        FROM vacation_liability_remeasurements WHERE company_id = :c
      """),
      {"c": booking.company},
    )
    return [dict(row) for row in result.mappings()]

  def stored_row(self, booking: Booking, entry_id: Any) -> dict[str, Any]:
    return {
      "as_of_date": "2026-06-25",
      "kind": "salary_run",
      "salary_run_id": str(booking.run_id),
      "journal_entry_id": str(entry_id) if entry_id is not None else None,
      "report": REMEASURE_REPORT,
    }

  @pytest.mark.asyncio
  async def test_an_accrual_run_books_exactly_the_accrual_and_never_reads_the_remeasurement(self, booking: Booking, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = self.fake_plan(monkeypatch, remeasure_plan(REMEASURE_LINES))
    run = booking.run(self.employees())
    await booking.book(run)
    assert asked == []
    assert await self.underlag(booking) == []
    vacation = booking.entry("Semesteravsättning")
    assert vacation["lines"] == build_salary_run_entry_lines(run, "Lön 2026-06", "1930")["vacationLines"]
    assert amount(lines_on(vacation, "2920")[0]["credit_amount"]) == 1200

  @pytest.mark.asyncio
  async def test_posts_the_difference_to_the_computed_liability_as_of_its_payment_date_counting_itself(
    self, booking: Booking, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked = self.fake_plan(monkeypatch, remeasure_plan(REMEASURE_LINES))
    real_upsert = salary_entries.upsert_run_remeasurement

    async def upsert(*args: Any, **kwargs: Any) -> None:
      booking.calls.append("underlag")
      await real_upsert(*args, **kwargs)

    monkeypatch.setattr(salary_entries, "upsert_run_remeasurement", upsert)
    result = await booking.book(self.remeasure_run(booking))

    assert asked == [("2026-06-25", str(booking.run_id))]
    vacation = booking.entry(REMEASURE_DESCRIPTION)
    assert vacation["lines"] == REMEASURE_LINES
    assert vacation["entry_date"] == "2026-06-25"
    assert_balanced(vacation)
    # The run's own accrual (1 200) is not booked: the remeasurement replaces it.
    assert "Lön 2026-06: Semesteravsättning" not in await booking.posted_descriptions()
    # The underlag is stored before anything posts, then linked to the verifikat.
    assert booking.calls.index("underlag") < booking.calls.index("commit")
    assert await self.underlag(booking) == [self.stored_row(booking, result["vacationEntry"]["id"])]

  @pytest.mark.asyncio
  async def test_nothing_beyond_a_krona_to_move_no_vacation_verifikat_the_calculation_is_still_stored(
    self, booking: Booking, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    self.fake_plan(monkeypatch, remeasure_plan([]))
    result = await booking.book(self.remeasure_run(booking))
    assert result["vacationEntry"] is None
    assert await self.underlag(booking) == [self.stored_row(booking, None)]

  @pytest.mark.asyncio
  async def test_a_retry_after_an_interruption_adopts_the_posted_remeasurement_instead_of_posting_it_again(
    self, booking: Booking, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    self.fake_plan(monkeypatch, remeasure_plan(REMEASURE_LINES))
    # First attempt: salary and avgifter post, then the vacation commit fails.
    booking.fail_commit = lambda input_: input_["description"].endswith("Semesterlöneskuld")
    with pytest.raises(RuntimeError, match="commit failed"):
      await booking.book(self.remeasure_run(booking))
    assert await booking.posted_descriptions() == ["Lön 2026-06", "Lön 2026-06: Arbetsgivaravgifter"]

    # Second attempt posts the vacation verifikat; a third (the run flip failed) adopts all three.
    booking.fail_commit = None
    second = await booking.book(self.remeasure_run(booking))
    booking.clear_calls()
    third = await booking.book(self.remeasure_run(booking))

    assert booking.drafted == []
    assert (await booking.posted_descriptions()).count(REMEASURE_DESCRIPTION) == 1
    assert str(third["vacationEntry"]["id"]) == str(second["vacationEntry"]["id"])
    # One underlag per run, linked again after the third attempt rewrote it.
    assert await self.underlag(booking) == [self.stored_row(booking, second["vacationEntry"]["id"])]

  @pytest.mark.asyncio
  async def test_a_remeasurement_that_cannot_be_computed_refuses_the_booking_before_anything_posts(
    self, booking: Booking, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    self.fake_plan(monkeypatch, {"ok": False, "code": "VALIDATION_ERROR"})
    with pytest.raises(SalaryEntriesError, match="Ingen räkenskapsperiod täcker 2026-06-25"):
      await booking.book(self.remeasure_run(booking))
    assert await booking.posted_descriptions() == []

  @pytest.mark.asyncio
  async def test_an_underlag_that_cannot_be_stored_refuses_the_booking_before_anything_posts(self, booking: Booking, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not in the TS test: upsertRunRemeasurement's throw."""
    self.fake_plan(monkeypatch, remeasure_plan(REMEASURE_LINES))
    await refuse(booking.session, "vacation_liability_remeasurements", "BEFORE INSERT")
    with pytest.raises(VacationLiabilityRemeasureError, match="Kunde inte spara beräkningen av semesterlöneskulden: boom"):
      await booking.book(self.remeasure_run(booking))
    assert booking.drafted == []

  @pytest.mark.asyncio
  async def test_a_verifikat_that_cannot_be_linked_still_stands_with_its_underlag(self, booking: Booking, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not in the TS test: linkRunRemeasurement answers the error, and the booking only logs it."""
    self.fake_plan(monkeypatch, remeasure_plan(REMEASURE_LINES))
    await refuse(booking.session, "vacation_liability_remeasurements", "BEFORE UPDATE")
    result = await booking.book(self.remeasure_run(booking))
    assert result["vacationEntry"] is not None
    assert await self.underlag(booking) == [self.stored_row(booking, None)]
