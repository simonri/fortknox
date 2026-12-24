"""Port of src/lib/salary/__tests__/run-underlag.test.ts (8 cases): build_salary_run_underlag and
salary_run_underlag_file_name.

The TS queued the run, the company, the roster, the posted vouchers and the account names on a mock client; here they
are rows (the vouchers are posted salary_payment entries of the run, conftest.salary_entry). getCompanyDisplayName's
mock is company_settings.company_name. The findCall scope assertions become rows of another run and another company
that must stay out; "skips the account-name lookup" is a chart the statement cannot reach; the failed voucher lookup is
a journal_entries the statement cannot reach. A posted line's null amount (the TS's 7510 credit) cannot be stored, the
columns are NOT NULL, so the case wraps the posted-voucher loader and nulls that amount on the way in, keeping the
`?? 0` branch exercised.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary import run_underlag
from api.salary.posted_run_entries import PostedSalaryEntriesReadError, load_posted_salary_run_entries
from api.salary.run_underlag import build_salary_run_underlag, salary_run_underlag_file_name
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee, rename_table, salary_entry
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SALARY_LINES = [("7210", 70000, 0, "Bruttolön"), ("2710", 0, 21000, "Skatt"), ("1930", 0, 49000, "Nettolön")]
AVGIFTER_LINES = [("7510", 21994, 0, None), ("2731", 0, 21994, None)]


async def run_row(session: AsyncSession, company: UUID, user: User, *, status: str = "booked", **values: object) -> UUID:
  await session.execute(text("UPDATE companies SET name = 'Gammalt Namn AB', org_number = '556677-8899' WHERE id = :c"), {"c": company})
  await session.execute(text("UPDATE company_settings SET company_name = 'Testbolaget AB' WHERE company_id = :c"), {"c": company})
  return await insert_run(session, company, user.id, period_month=8, payment_date="2026-08-25", status=status, **values)


async def posted(session: AsyncSession, company: UUID, user: User, run_id: UUID, lines: list[tuple[str, int, int, str | None]], **values: Any) -> UUID:
  """A posted salary_payment verifikat of the run whose lines carry the TS's line descriptions."""
  return await salary_entry(session, company, user.id, run_id, [line[:3] for line in lines], line_descriptions=[line[3] for line in lines], **values)


async def post_vouchers(session: AsyncSession, company: UUID, user: User, run_id: UUID) -> None:
  """The run's two posted verifikat, L8 and L9, linked from the run as booking leaves them."""
  salary = await posted(session, company, user, run_id, SALARY_LINES, description="Lön augusti 2026", voucher_series="L", voucher_number=8)
  avgifter = await posted(
    session, company, user, run_id, AVGIFTER_LINES, description="Lön augusti 2026: Arbetsgivaravgifter", voucher_series="L", voucher_number=9
  )
  await session.execute(text("UPDATE salary_runs SET salary_entry_id = :s, avgifter_entry_id = :a WHERE id = :r"), {"s": salary, "a": avgifter, "r": run_id})


async def name_accounts(session: AsyncSession, company: UUID) -> None:
  """The chart names the TS served: 7210 and 2710 named, 7510 without a row in the chart."""
  await session.execute(
    text("UPDATE chart_of_accounts SET account_name = 'Löner till tjänstemän' WHERE company_id = :c AND account_number = '7210'"), {"c": company}
  )
  await session.execute(text("UPDATE chart_of_accounts SET account_name = 'Personalskatt' WHERE company_id = :c AND account_number = '2710'"), {"c": company})
  await session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number = '7510'"), {"c": company})


async def sre(session: AsyncSession, company: UUID, user: User, run_id: UUID, name: tuple[str, str], pnr: str, *figures: float) -> None:
  gross, tax, avgifter, vacation = figures
  eid = await insert_employee(session, company, user.id, first_name=name[0], last_name=name[1], personnummer=pnr)
  await insert_run_employee(
    session,
    company,
    run_id,
    eid,
    gross_salary=gross,
    tax_withheld=tax,
    net_salary=gross - tax,
    avgifter_amount=avgifter,
    avgifter_basis=gross,
    avgifter_rate=0.3142,
    avgifter_category="standard",
    vacation_accrual=vacation,
    vacation_accrual_avgifter=0,
  )


class TestBuildSalaryRunUnderlag:
  pytestmark = pytest.mark.asyncio

  async def test_returns_salary_run_not_found_for_an_unknown_run(self, session: AsyncSession, company: UUID) -> None:
    result = await build_salary_run_underlag(session, company, "00000000-0000-0000-0000-000000000001")
    assert result == {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}

  @pytest.mark.parametrize("status", ["draft", "review", "approved", "paid"])
  async def test_refuses_a_run_with_no_verifikat_to_be_underlag_for(self, session: AsyncSession, user: User, company: UUID, status: str) -> None:
    run_id = await run_row(session, company, user, status=status)
    result = await build_salary_run_underlag(session, company, str(run_id))
    assert result == {"ok": False, "code": "SALARY_RUN_UNDERLAG_NOT_BOOKED"}

  async def test_carries_the_per_employee_lonejournal_figures_totals_and_the_posted_verifikat_with_account_names(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def null_7510_credit(*args: Any) -> dict[str, Any]:
      posted = await load_posted_salary_run_entries(*args)
      for line in posted["avgifterEntry"]["lines"]:
        if line["account_number"] == "7510":
          line["credit_amount"] = None
      return posted

    monkeypatch.setattr(run_underlag, "load_posted_salary_run_entries", null_7510_credit)
    run_id = await run_row(session, company, user)
    await sre(session, company, user, run_id, ("Örjan", "Berg"), "199001011234", 40000, 12000, 12568, 4800)
    await sre(session, company, user, run_id, ("Anna", "Ek"), "198502021234", 30000, 9000, 9426, 3600)
    await post_vouchers(session, company, user, run_id)
    await name_accounts(session, company)
    # Scoped to the company and to this run: another run's roster and another company's chart stay out.
    other_run = await insert_run(session, company, user.id, period_month=7)
    await sre(session, company, user, other_run, ("Bo", "Annan"), "197001011234", 99999, 1, 1, 1)
    other_company = await make_company(session, user, name="Annat AB", active=False)
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance)
        VALUES (:u, :c, '7510', 'Fel bolags namn', 7, '75', 'expense', 'debit')
      """),
      {"u": user.id, "c": other_company},
    )

    result = await build_salary_run_underlag(session, company, str(run_id), datetime(2026, 9, 1, 10, 0, tzinfo=UTC))
    assert result["ok"] is True
    data = result["data"]

    # Current company name, as on the payslip; org number from the one reader.
    assert data["companyName"] == "Testbolaget AB"
    assert data["companyOrgNumber"] == "556677-8899"
    assert data["generatedAt"] == "2026-09-01T10:00:00.000Z"
    assert data["isCorrection"] is False
    assert data["corrected"] is False

    # Sorted by name, Swedish collation: Ö after A.
    assert [r["employeeName"] for r in data["rows"]] == ["Anna Ek", "Örjan Berg"]
    assert data["totals"]["grossSalary"] == 70000
    assert data["totals"]["taxWithheld"] == 21000
    assert data["totals"]["netSalary"] == 49000
    assert data["totals"]["avgifterAmount"] == 21994
    assert data["totals"]["vacationAccrual"] == 8400
    # Whole-krona salaries: the öre-exact avgift already is the declared one.
    assert data["declaredAvgifter"] is None

    assert len(data["entries"]) == 2
    assert data["entries"][0]["voucher"] == "L8"
    assert data["entries"][0]["lines"][0] == {
      "account_number": "7210",
      "account_name": "Löner till tjänstemän",
      "line_description": "Bruttolön",
      "debit_amount": 70000,
      "credit_amount": 0,
    }
    assert data["entries"][0]["totalDebit"] == 70000
    assert data["entries"][0]["totalCredit"] == 70000
    # A null amount is a zero on the page; an account without a chart row of this company has no name.
    assert data["entries"][1]["lines"][0]["credit_amount"] == 0
    assert data["entries"][1]["lines"][0]["account_name"] is None

  async def test_carries_the_whole_krona_avgift_the_agi_declares_when_it_differs_from_the_ore_exact_total(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    """crm#1149: 3 456,78 x 31,42 % = 1 086,12 öre-exact; the AGI declares trunc(3 456 x 31,42 %) = 1 085."""
    run_id = await run_row(session, company, user, calculation_params='{"avgifterTotal": 0.3142}')
    await sre(session, company, user, run_id, ("Anna", "Ek"), "198502021234", 3456.78, 0, 1086.12, 0)

    result = await build_salary_run_underlag(session, company, str(run_id))

    assert result["ok"] is True
    assert result["data"]["totals"]["avgifterAmount"] == 1086.12
    assert result["data"]["declaredAvgifter"] == 1085

  async def test_reads_the_org_number_the_settings_hold_before_the_companys(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await run_row(session, company, user)
    await session.execute(text("UPDATE company_settings SET org_number = '556036-0793' WHERE company_id = :c"), {"c": company})
    result = await build_salary_run_underlag(session, company, str(run_id))
    assert result["data"]["companyOrgNumber"] == "556036-0793"

  async def test_prints_a_corrected_run_with_its_original_verifikat(self, session: AsyncSession, user: User, company: UUID) -> None:
    """correct-run only flips the status to 'corrected' and storno-reverses the entries; the run's *_entry_id
    columns stay, so the underlag still names the vouchers it was booked with."""
    run_id = await run_row(session, company, user, status="corrected")
    await post_vouchers(session, company, user, run_id)

    corrected = await build_salary_run_underlag(session, company, str(run_id))

    assert corrected["ok"] is True
    assert corrected["data"]["corrected"] is True
    assert [e["voucher"] for e in corrected["data"]["entries"]] == ["L8", "L9"]

  async def test_marks_a_correction_run_and_skips_the_account_name_lookup_when_nothing_was_posted(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await run_row(session, company, user, is_correction=True)
    await rename_table(session, "chart_of_accounts")

    correction = await build_salary_run_underlag(session, company, str(run_id))

    assert correction["ok"] is True
    assert correction["data"]["isCorrection"] is True
    assert correction["data"]["entries"] == []

  async def test_throws_when_the_posted_voucher_lookup_fails_never_prints_an_underlag_without_its_verifikat(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await run_row(session, company, user)
    await rename_table(session, "journal_entries")

    with pytest.raises(PostedSalaryEntriesReadError, match="Kunde inte läsa lönekörningens bokförda verifikat"):
      await build_salary_run_underlag(session, company, str(run_id))


def test_salary_run_underlag_file_name_names_the_period_and_marks_a_correction_run() -> None:
  assert salary_run_underlag_file_name({"periodYear": 2026, "periodMonth": 8, "isCorrection": False}) == "lonesammanstallning_2026-08.pdf"
  assert salary_run_underlag_file_name({"periodYear": 2026, "periodMonth": 11, "isCorrection": True}) == "lonesammanstallning_2026-11_rattelse.pdf"
