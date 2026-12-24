"""Port of src/lib/salary/__tests__/posted-run-entries.test.ts (6 cases): the bank account a posted salary verifikat
credits the net pay on, what a booked run's payment file pays from (crm#1483)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.salary.posted_run_entries import PostedSalaryEntriesReadError, booked_net_pay_account, load_posted_salary_run_entries, posted_net_pay_account
from api.tests.salary.conftest import insert_run, rename_table, salary_entry
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def entry(*lines: tuple[str, float, float]) -> dict[str, Any]:
  return {
    "description": "Lön 2026-04",
    "journal_entry_id": "je-salary",
    "voucher": "K-12",
    "lines": [{"account_number": a, "line_description": "", "debit_amount": d, "credit_amount": c} for a, d, c in lines],
  }


class TestPostedNetPayAccount:
  async def test_names_the_bank_account_the_net_pay_is_credited_on(self) -> None:
    assert posted_net_pay_account(entry(("7210", 26000, 0), ("2710", 0, 6000), ("1931", 0, 20000))) == "1931"

  async def test_takes_the_account_with_the_largest_net_credit_when_a_rattelse_spread_the_net_pay(self) -> None:
    assert posted_net_pay_account(entry(("7210", 26000, 0), ("2710", 0, 6000), ("1930", 0, 15000), ("1931", 0, 5000))) == "1930"
    # A struck-and-replaced leg nets out on its account.
    replaced = entry(("7210", 26000, 0), ("2710", 0, 6000), ("1930", 0, 20000), ("1930", 20000, 0), ("1940", 0, 20000))
    assert posted_net_pay_account(replaced) == "1940"

  async def test_answers_none_with_no_verifikat_or_no_bank_credit(self) -> None:
    assert posted_net_pay_account(None) is None
    assert posted_net_pay_account(entry(("7210", 6000, 0), ("2710", 0, 6000))) is None


class TestBookedNetPayAccount:
  async def test_reads_the_posted_salary_verifikat_of_a_booked_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await insert_run(session, company, user.id)
    entry_id = await salary_entry(session, company, user.id, run_id, [("7210", 26000, 0), ("2710", 0, 6000), ("1931", 0, 20000)], voucher_number=12)
    run = {"id": str(run_id), "status": "booked", "salary_entry_id": str(entry_id)}
    assert await booked_net_pay_account(session, company, run) == "1931"
    assert await booked_net_pay_account(session, uuid4(), run) is None

  async def test_reads_nothing_for_a_run_that_is_not_booked(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "journal_entries")
    for status in ("approved", "paid", "booked"):
      assert await booked_net_pay_account(session, company, {"id": str(uuid4()), "status": status, "salary_entry_id": None}) is None

  async def test_raises_on_a_failed_read_instead_of_guessing_the_account(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "journal_entries")
    with pytest.raises(PostedSalaryEntriesReadError):
      await booked_net_pay_account(session, company, {"id": str(uuid4()), "status": "booked", "salary_entry_id": str(uuid4())})


@pytest.mark.parametrize(("series", "number", "label"), [("L", 8, "L8"), ("l", 8, "L8"), ("", 8, "A8"), ("L", 0, None)])
async def test_labels_the_voucher_through_format_voucher(session: AsyncSession, user: User, company: UUID, series: str, number: int, label: str | None) -> None:
  """Not in the TS test: no label without a voucher number, the series in uppercase and 'A' without one."""
  run_id = await insert_run(session, company, user.id)
  entry_id = await salary_entry(session, company, user.id, run_id, [("7210", 100, 0), ("1930", 0, 100)], voucher_series=series, voucher_number=number)
  posted = await load_posted_salary_run_entries(session, company, {"id": str(run_id), "salary_entry_id": str(entry_id)})
  assert posted["salaryEntry"] is not None
  assert posted["salaryEntry"]["voucher"] == label
