"""Port of tests/pg/salary-correction-pays-difference.pg.test.ts (20261027213117_salary_correction_pays_difference.sql).

salary_run_payable_amounts: an ordinary run pays its effective net; a correction run pays the difference against what the
chain of runs it replaces already paid, the largest effective net on the chain; a new employee in full; an overpaid or
removed employee a negative amount; a broken chain nothing. Its agreement with api.salary.payment.payable,
create_salary_payment_orders paying only a positive payable, and salary_run_paid_by_bank moving a correction to paid once
every positive payable is executed.

Dropped under PLAN 4.1 step 4 (no client database roles): 'is the service role's alone to execute', the EXECUTE grants."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.salary.payment.payable import CorrectionPaidBefore, paid_before_from_chain, payable_amount
from api.salary.payment.salary_payment_orders import create_salary_payment_orders
from api.tests.fixtures.payroll import insert_employee, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import insert_cash_account, scalar, seed_company
from api.tests.integrity.test_pg_payment_orders_salary import DEBTOR, execute, rows, run_row
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True, slots=True)
class Figures:
  net: str
  tax: str
  tax_override: str | None = None

  def payable_row(self, employee_id: UUID) -> dict[str, Any]:
    """The roster row api.salary.payment.payable reads."""
    return {
      "employee_id": str(employee_id),
      "name": str(employee_id),
      "net_salary": Decimal(self.net),
      "tax_withheld": Decimal(self.tax),
      "tax_withheld_override": None if self.tax_override is None else Decimal(self.tax_override),
    }


type Roster = dict[UUID, Figures]

ANNA = Figures("28291", "6709")
# Computed with 7 134 tax, overridden to 7 000: pays 28 000.
BERTIL = Figures("27866", "7134", "7000")


@dataclass(frozen=True, slots=True)
class Company:
  company_id: UUID
  user_id: UUID
  cash_account_id: UUID
  anna: UUID
  bertil: UUID
  cecilia: UUID
  david: UUID


async def _seed(session: AsyncSession) -> Company:
  s = await seed_company(session)
  cash_account_id = await insert_cash_account(session, s.company_id, "1930", source="enable_banking")
  employees = [
    await insert_employee(session, s.company_id, s.user_id, first_name=first, last_name=last, clearing_number="6000", bank_account_number="123456789")
    for first, last in (("Anna", "Andersson"), ("Bertil", "Berg"), ("Cecilia", "Ceder"), ("David", "Dahl"))
  ]
  return Company(s.company_id, s.user_id, cash_account_id, *employees)


async def _insert_run(session: AsyncSession, c: Company, status: str, roster: Roster, corrects: UUID | None = None) -> UUID:
  """A run with its roster; `corrects` makes it a correction run of that run."""
  run_id = await insert_salary_run(session, c.company_id, c.user_id, status=status, is_correction=corrects is not None, corrects_run_id=corrects)
  for employee_id, f in roster.items():
    override = {} if f.tax_override is None else {"tax_withheld_override": Decimal(f.tax_override), "override_reason": "Jämkning"}
    await insert_run_employee(
      session, c.company_id, run_id, employee_id, gross_salary=35000, net_salary=Decimal(f.net), tax_withheld=Decimal(f.tax), **override
    )
  return run_id


async def _payables(session: AsyncSession, c: Company, run_id: UUID) -> dict[UUID, tuple[str, str, str | None]]:
  """(effective_net, paid_before, payable) by employee."""
  found = await rows(
    session,
    "SELECT employee_id, effective_net::text, paid_before::text, payable::text FROM salary_run_payable_amounts(:c, :r)",
    c=c.company_id,
    r=run_id,
  )
  return {row["employee_id"]: (row["effective_net"], row["paid_before"], row["payable"]) for row in found}


async def _create_orders(session: AsyncSession, c: Company, run_id: UUID) -> dict[str, Any]:
  async with session.begin_nested():
    return await create_salary_payment_orders(
      session,
      company_id=c.company_id,
      salary_run_id=str(run_id),
      cash_account_id=str(c.cash_account_id),
      debtor_snapshot=DEBTOR,
      requested_execution_date="2026-10-27",
      reference="Lön 2026-10",
      idempotency_key=str(uuid4()),
      confirmed_unpaid=False,
      user_id=c.user_id,
    )


async def _created(session: AsyncSession, c: Company, run_id: UUID) -> dict[UUID, tuple[str, Decimal]]:
  """The orders one call made: (order id, amount) by employee."""
  result = await _create_orders(session, c, run_id)
  assert result["ok"] is True, result
  return {UUID(order["employee_id"]): (order["id"], Decimal(str(order["amount"]))) for order in result["orders"]}


def _amounts(orders: dict[UUID, tuple[str, Decimal]]) -> dict[UUID, Decimal]:
  return {employee_id: amount for employee_id, (_, amount) in orders.items()}


class TestSalaryRunPayableAmounts:
  async def test_pays_an_ordinary_run_its_effective_net_the_figure_create_salary_payment_orders_paid_before(self, session: AsyncSession) -> None:
    c = await _seed(session)
    run = await _insert_run(session, c, "approved", {c.anna: ANNA, c.bertil: BERTIL, c.cecilia: Figures("0", "0")})
    assert await _payables(session, c, run) == {
      c.anna: ("28291.00", "0", "28291.00"),
      c.bertil: ("28000.00", "0", "28000.00"),
      c.cecilia: ("0.00", "0", "0.00"),
    }

  async def test_pays_a_correction_the_difference_raised_unchanged_lowered_new_and_removed_employees(self, session: AsyncSession) -> None:
    c = await _seed(session)
    original = await _insert_run(session, c, "corrected", {c.anna: ANNA, c.bertil: BERTIL, c.cecilia: Figures("20000", "5000")})
    # Anna up 1 200,50, Bertil unchanged, David new, Cecilia removed.
    correction = await _insert_run(session, c, "approved", {c.anna: Figures("29491.5", "6709"), c.bertil: BERTIL, c.david: Figures("15000", "3000")}, original)
    assert await _payables(session, c, correction) == {
      c.anna: ("29491.50", "28291.00", "1200.50"),
      c.bertil: ("28000.00", "28000.00", "0.00"),
      c.david: ("15000.00", "0", "15000.00"),
      c.cecilia: ("0", "20000.00", "-20000.00"),
    }

  async def test_over_a_chain_of_two_corrections_counts_the_most_the_chain_paid_never_what_a_lowering_correction_kept_back(self, session: AsyncSession) -> None:
    c = await _seed(session)
    original = await _insert_run(session, c, "corrected", {c.anna: Figures("30000", "9000"), c.bertil: Figures("28000", "7000")})
    # Anna up to 31 000 (paid 1 000); Bertil down to 27 000 (nothing paid back).
    first = await _insert_run(session, c, "corrected", {c.anna: Figures("31000", "9000"), c.bertil: Figures("27000", "7000")}, original)
    second = await _insert_run(session, c, "approved", {c.anna: Figures("31500", "9000"), c.bertil: Figures("28100", "7000")}, first)
    payables = await _payables(session, c, second)
    assert payables[c.anna] == ("31500.00", "31000.00", "500.00")
    assert payables[c.bertil] == ("28100.00", "28000.00", "100.00")

  async def test_agrees_with_payable_py_on_every_employee_of_a_chain(self, session: AsyncSession) -> None:
    c = await _seed(session)
    rosters: list[Roster] = [
      {c.anna: Figures("30000.4", "9000"), c.bertil: Figures("28000", "7134", "7000"), c.cecilia: Figures("100", "0")},
      {c.anna: Figures("29999.99", "9000"), c.bertil: Figures("28500.25", "7134"), c.david: Figures("50", "0")},
      {c.anna: Figures("30100.01", "9000", "8999.99"), c.bertil: Figures("27000.75", "7134"), c.david: Figures("75.5", "0")},
    ]
    original = await _insert_run(session, c, "corrected", rosters[0])
    first = await _insert_run(session, c, "corrected", rosters[1], original)
    second = await _insert_run(session, c, "approved", rosters[2], first)

    chain = [f.payable_row(employee_id) for roster in (rosters[1], rosters[0]) for employee_id, f in roster.items()]
    paid_before = CorrectionPaidBefore(str(first), [str(first), str(original)], paid_before_from_chain(chain))

    in_sql = {employee_id: float(payable or "nan") for employee_id, (_, _, payable) in (await _payables(session, c, second)).items()}
    in_python = {employee_id: payable_amount(f.payable_row(employee_id), str(employee_id), paid_before) for employee_id, f in rosters[2].items()}
    # Cecilia is on the chain only: the SQL names the overpayment the module names.
    assert in_sql == {**in_python, c.cecilia: -100}

  async def test_pays_nothing_on_a_guess_when_the_corrected_run_is_not_in_the_company(self, session: AsyncSession) -> None:
    c = await _seed(session)
    other = await _seed(session)
    elsewhere = await _insert_run(session, other, "corrected", {other.anna: Figures("1000", "0")})
    correction = await _insert_run(session, c, "approved", {c.anna: Figures("30000", "9000")}, elsewhere)
    assert (await _payables(session, c, correction))[c.anna][2] is None
    result = await _create_orders(session, c, correction)
    assert (result["ok"], result.get("code")) == (False, "nothing_to_pay")


class TestCreateSalaryPaymentOrdersOnACorrectionRun:
  async def test_pays_only_a_positive_difference_a_new_employee_in_full_and_never_an_overpaid_or_removed_employee(self, session: AsyncSession) -> None:
    c = await _seed(session)
    original = await _insert_run(session, c, "corrected", {c.anna: ANNA, c.bertil: BERTIL, c.cecilia: Figures("20000", "5000")})
    # Anna up 1 200, Bertil down 366 (overpaid), David new, Cecilia removed.
    roster = {c.anna: Figures("29491", "6709"), c.bertil: Figures("27500", "7134", "7000"), c.david: Figures("15000", "3000")}
    correction = await _insert_run(session, c, "approved", roster, original)
    assert _amounts(await _created(session, c, correction)) == {c.anna: 1200, c.david: 15000}

  async def test_has_nothing_to_pay_when_the_correction_raises_nobody(self, session: AsyncSession) -> None:
    c = await _seed(session)
    original = await _insert_run(session, c, "corrected", {c.anna: ANNA})
    correction = await _insert_run(session, c, "approved", {c.anna: Figures("28000", "6709")}, original)
    result = await _create_orders(session, c, correction)
    assert (result["ok"], result.get("code")) == (False, "nothing_to_pay")
    assert result["details"]["in_payment"] == 0
    assert await scalar(session, "SELECT count(*) FROM payment_orders WHERE salary_run_id = :r", r=correction) == 0

  async def test_moves_the_correction_to_paid_once_every_positive_difference_is_executed_without_waiting_for_the_unchanged(self, session: AsyncSession) -> None:
    c = await _seed(session)
    unchanged = Figures("27866", "7134")
    original = await _insert_run(session, c, "corrected", {c.anna: ANNA, c.bertil: unchanged})
    correction = await _insert_run(session, c, "approved", {c.anna: Figures("29291", "6709"), c.bertil: unchanged}, original)
    orders = await _created(session, c, correction)
    assert list(orders) == [c.anna]
    await execute(session, orders[c.anna][0])
    assert (await run_row(session, correction))[0] == "paid"

  async def test_still_pays_and_settles_an_ordinary_run_as_before(self, session: AsyncSession) -> None:
    c = await _seed(session)
    run = await _insert_run(session, c, "approved", {c.anna: ANNA, c.bertil: BERTIL, c.cecilia: Figures("0", "0")})
    orders = await _created(session, c, run)
    assert _amounts(orders) == {c.anna: 28291, c.bertil: 28000}

    await execute(session, orders[c.anna][0])
    assert (await run_row(session, run))[0] == "approved"
    await execute(session, orders[c.bertil][0])
    assert (await run_row(session, run))[0] == "paid"
