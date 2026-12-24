"""Port of src/lib/salary/payment/__tests__/payable.test.ts (13 cases). The chain reads run over real rows instead of a
table mock."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.money import js_math_round
from api.salary.payment.effective_net import effective_net_payout_double
from api.salary.payment.payable import (
  CorrectionPaidBefore,
  load_correction_paid_before,
  overpaid_employees,
  overpaid_sentence_sv,
  paid_before_from_chain,
  payable_amount,
)
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee, rename_table
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def row(employee_id: str, net: float, name: str | None = None, tax: float = 0, override: float | None = None) -> dict[str, Any]:
  return {
    "employee_id": employee_id,
    "name": employee_id if name is None else name,
    "net_salary": net,
    "tax_withheld": tax,
    "tax_withheld_override": override,
  }


def chain_of(*runs: list[dict[str, Any]]) -> CorrectionPaidBefore:
  return CorrectionPaidBefore("run-0", [f"run-{i}" for i in range(len(runs))], paid_before_from_chain([r for run in runs for r in run]))


class TestPayableAmount:
  async def test_pays_an_ordinary_run_its_effective_net(self) -> None:
    samples: list[tuple[float, float, float | None]] = [
      (28291, 6709, None),
      (27866, 7134, 7000),
      (0, 0, None),
      (12345.67, 3456.78, 3000.01),
      (10.07, 0.01, 0.02),
      (-150.5, 0, None),
    ]
    for net, tax, override in samples:
      values = row("e", net, tax=tax, override=override)
      assert payable_amount(values, "e", None) == js_math_round(effective_net_payout_double(values) * 100) / 100

  async def test_pays_a_correction_the_difference_against_what_the_corrected_run_paid(self) -> None:
    paid = chain_of([row("anna", 28291)])
    assert payable_amount(row("anna", 29291.5), "anna", paid) == 1000.5
    assert payable_amount(row("anna", 28291), "anna", paid) == 0
    assert payable_amount(row("anna", 27000), "anna", paid) == -1291

  async def test_reads_the_effective_net_on_both_sides_a_tax_override_included(self) -> None:
    # The original paid 27 866 + (7 134 - 7 000) = 28 000; the correction drops the override.
    paid = chain_of([row("bertil", 27866, "Bertil", 7134, 7000)])
    assert payable_amount(row("bertil", 28500, "Bertil", 7134), "bertil", paid) == 500

  async def test_pays_an_employee_new_on_the_correction_the_full_net(self) -> None:
    assert payable_amount(row("david", 21000), "david", chain_of([row("anna", 28291)])) == 21000

  async def test_over_a_chain_of_two_corrections_pays_only_what_neither_earlier_run_paid(self) -> None:
    paid = chain_of([row("anna", 31000)], [row("anna", 30000)])
    assert payable_amount(row("anna", 31500), "anna", paid) == 500

  async def test_never_pays_back_what_an_earlier_correction_lowered(self) -> None:
    paid = chain_of([row("anna", 29000)], [row("anna", 30000)])
    assert payable_amount(row("anna", 30000), "anna", paid) == 0
    assert payable_amount(row("anna", 30200), "anna", paid) == 200


class TestPaidBeforeFromChain:
  async def test_takes_the_largest_effective_net_per_employee_never_below_zero(self) -> None:
    paid = paid_before_from_chain([row("anna", 100, "Anna"), row("anna", 300, "Anna"), row("anna", 200, "Anna"), row("cecilia", -50, "Cecilia")])
    assert {k: (v.amount, v.name) for k, v in paid.items()} == {"anna": (300, "Anna"), "cecilia": (0, "Cecilia")}


class TestOverpaidEmployees:
  async def test_is_empty_for_an_ordinary_run(self) -> None:
    assert await overpaid_employees([row("anna", -10)], None) == []

  async def test_names_an_employee_whose_net_is_lower_and_one_removed_by_name(self, session: AsyncSession) -> None:
    paid = chain_of([row("anna", 28291, "Anna Andersson"), row("bertil", 28000, "Bertil Berg"), row("cecilia", 0, "Cecilia Ceder")])
    on_correction = [row("anna", 27000.25, "Anna Andersson"), row("david", 100, "David Dahl")]
    assert await overpaid_employees(on_correction, paid, session) == [
      {"employee_id": "anna", "name": "Anna Andersson", "amount": 1290.75},
      # Removed: everything paid before was too much. Cecilia was paid nothing.
      {"employee_id": "bertil", "name": "Bertil Berg", "amount": 28000},
    ]


class TestOverpaidSentence:
  async def test_names_every_overpaid_employee_and_claims_nothing_about_deducting_it(self) -> None:
    overpaid = [
      {"employee_id": "anna", "name": "Anna Andersson", "amount": 1290.75},
      {"employee_id": "bertil", "name": "Bertil Berg", "amount": 300},
    ]
    assert overpaid_sentence_sv(overpaid, lambda amount: f"{amount} kr") == (
      "Enligt rättelsen har Anna Andersson (1290.75 kr), Bertil Berg (300 kr) fått för mycket utbetalt; det ingår inte i betalningen och dras "
      + "inte av automatiskt, så hantera det separat."
    )
    assert overpaid_sentence_sv([], str) is None


class TestLoadCorrectionPaidBefore:
  async def test_reads_nothing_for_an_ordinary_run(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "salary_runs")
    result = await load_correction_paid_before(session, company, {"id": str(uuid4()), "corrects_run_id": None})
    assert (result.ok, result.paid_before) == (True, None)

  async def test_walks_the_chain_to_the_first_ordinary_run_and_reads_every_roster_company_scoped(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    original = await insert_run(session, company, user.id, status="corrected")
    first = await insert_run(session, company, user.id, status="corrected", is_correction=True, corrects_run_id=original)
    anna = await insert_employee(session, company, user.id, first_name="Anna", last_name="Andersson")
    bertil = await insert_employee(session, company, user.id, personnummer="190203050009", first_name="Bertil", last_name="Berg")
    await insert_run_employee(session, company, original, anna, net_salary=30000, tax_withheld=9000)
    await insert_run_employee(session, company, first, anna, net_salary=31000, tax_withheld=9500)
    await insert_run_employee(
      session, company, original, bertil, net_salary=20000, tax_withheld=5000, tax_withheld_override=4000, override_reason="Jämkning enligt beslut"
    )
    run = {"id": str(uuid4()), "corrects_run_id": str(first)}
    result = await load_correction_paid_before(session, company, run)
    assert result.ok and result.paid_before is not None
    assert result.paid_before.corrects_run_id == str(first)
    assert result.paid_before.chain_run_ids == [str(first), str(original)]
    assert {k: (v.amount, v.name) for k, v in result.paid_before.by_employee.items()} == {
      str(anna): (31000, "Anna Andersson"),
      str(bertil): (21000, "Bertil Berg"),
    }
    assert not (await load_correction_paid_before(session, uuid4(), run)).ok

  async def test_refuses_rather_than_guesses_when_the_chain_cannot_be_read_or_loops(self, session: AsyncSession, user: User, company: UUID) -> None:
    missing = await load_correction_paid_before(session, company, {"id": str(uuid4()), "corrects_run_id": str(uuid4())})
    assert not missing.ok

    a = await insert_run(session, company, user.id, status="corrected")
    b = await insert_run(session, company, user.id, status="corrected", is_correction=True, corrects_run_id=a)
    failing_run = {"id": str(uuid4()), "corrects_run_id": str(a)}
    async with session.begin_nested() as nested:
      await rename_table(session, "salary_run_employees")
      assert not (await load_correction_paid_before(session, company, failing_run)).ok
      await nested.rollback()

    await session.execute(text("UPDATE salary_runs SET corrects_run_id = :b WHERE id = :a"), {"a": a, "b": b})
    assert not (await load_correction_paid_before(session, company, failing_run)).ok
