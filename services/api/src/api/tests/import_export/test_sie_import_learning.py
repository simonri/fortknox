"""Port of src/lib/import/__tests__/sie-import-learning.test.ts (12 cases). The untransferred results are read
from real books; the template learning and the party suggestions have suites of their own and are replaced here, as there."""

from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import pytest_asyncio
from api.reports import imbalance_diagnosis
from api.sie import import_learning
from api.sie.import_learning import UntransferredDiagnosis, diagnose_untransferred_results, learn_from_completed_sie_import, vouchers_for_learning
from api.sie.job_contract import now_ms
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.import_export.sie_files import mapping, voucher
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

COMPANY, IMPORT, USER, ACTOR = (UUID(int=n) for n in range(1, 5))
JOB: dict[str, Any] = {"id": IMPORT, "company_id": COMPANY, "user_id": USER, "execution_actor_id": None, "job_state": "completed", "job_kind": "import"}
PARTIES = {"observed": 3, "suggested": 2, "skipped": 1, "created": 2, "attached": 0, "identities": 0, "facts": 0, "merged": 0}
VOUCHERS = [voucher("A", 1, ("6212", 100), ("1930", -100), description="Telia")]


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> UUID:
  """2023 and 2024 each hold a result nobody moved to equity; 2025 is the imported year."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  for year, result in ((2023, Decimal(100)), (2024, Decimal("12345.50")), (2025, Decimal(7))):
    period_id = await insert_fiscal_period(
      session, user_id, company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=f"Räkenskapsår {year}"
    )
    await insert_posted_journal_entry(
      session,
      Seeded(user_id, company_id, period_id),
      voucher_number=1,
      entry_date=date(year, 3, 1),
      lines=[Line("1930", debit_amount=result), Line("3001", credit_amount=result)],
    )
  return company_id


@pytest.mark.asyncio
class TestDiagnoseUntransferredResults:
  async def test_turns_each_untransferred_year_into_a_warning_and_a_notice(self, session: AsyncSession, company: UUID) -> None:
    diagnosis = await diagnose_untransferred_results(session, company, "2025-01-01")
    assert [(found["period_name"], found["pl_net"]) for found in diagnosis.results] == [
      ("Räkenskapsår 2023", Decimal(100)),
      ("Räkenskapsår 2024", Decimal("12345.50")),
    ]
    amount = "12\u00a0345,50\u00a0kr"
    assert len(diagnosis.warnings) == 2
    assert diagnosis.warnings[1].startswith(f"Resultatet för Räkenskapsår 2024 ({amount}) har inte förts om till eget kapital")
    assert diagnosis.notices[1] == {
      "code": "sie_untransferred_result",
      "severity": "notice",
      "params": {"period": "Räkenskapsår 2024", "amount": amount},
    }
    # Only the years before the imported one reach its opening balance.
    assert [found["period_name"] for found in (await diagnose_untransferred_results(session, company, "2024-01-01")).results] == ["Räkenskapsår 2023"]

  async def test_checks_every_earlier_year_when_the_import_has_no_year_start(self, session: AsyncSession, company: UUID) -> None:
    diagnosis = await diagnose_untransferred_results(session, company, None)
    assert [found["period_name"] for found in diagnosis.results] == ["Räkenskapsår 2023", "Räkenskapsår 2024"]
    assert await diagnose_untransferred_results(session, COMPANY, None) == UntransferredDiagnosis([], [], [])

  async def test_a_failed_check_reports_nothing(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def statement_fails(session: AsyncSession, *_args: Any, **_kwargs: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(imbalance_diagnosis, "find_untransferred_results", statement_fails)
    assert await diagnose_untransferred_results(session, company, "2025-01-01") == UntransferredDiagnosis([], [], [])
    # The import goes on in the same transaction.
    assert await session.scalar(text("SELECT 1")) == 1


class TestVouchersForLearning:
  def test_moves_each_line_onto_the_company_account_and_keeps_the_rest(self) -> None:
    source = {**VOUCHERS[0], "lines": [{"account": "6212", "amount": 100, "description": "line"}, {"account": "1930", "amount": -100}]}
    learnable = vouchers_for_learning([source], [mapping("6212", "6211"), mapping("1930", "1930")])
    assert learnable == [{**source, "lines": [{"account": "6211", "amount": 100, "description": "line"}, {"account": "1930", "amount": -100}]}]

  def test_leaves_out_a_voucher_with_a_line_on_an_unmapped_account(self) -> None:
    unknown = voucher("A", 2, ("9999", 100), ("1930", -100), description="Okänd")
    learnable = vouchers_for_learning([*VOUCHERS, unknown], [mapping("6212", "6212"), mapping("1930", "1930"), mapping("9999", "")])
    assert [found["description"] for found in learnable] == ["Telia"]


class Helpers:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.templates, self.parties = AsyncMock(return_value=4), AsyncMock(return_value=PARTIES)
    monkeypatch.setattr(import_learning, "populate_templates_from_sie_vouchers", self.templates)
    monkeypatch.setattr(import_learning, "suggest_parties_for_company", self.parties)


@pytest.fixture
def helpers(monkeypatch: pytest.MonkeyPatch) -> Helpers:
  return Helpers(monkeypatch)


async def refused_statement(session: AsyncSession, *_args: Any) -> None:
  await session.execute(text("SELECT 1 / 0"))


@pytest.mark.asyncio
class TestLearnFromCompletedSIEImport:
  async def test_learns_templates_and_suggests_parties(self, session: AsyncSession, helpers: Helpers) -> None:
    summary = await learn_from_completed_sie_import(session, {**JOB, "execution_actor_id": ACTOR}, VOUCHERS)
    helpers.templates.assert_awaited_once_with(session, COMPANY, VOUCHERS)
    helpers.parties.assert_awaited_once_with(session, COMPANY, ACTOR)
    assert summary == {"templates": 4, "parties": PARTIES}

  async def test_starts_no_party_suggestions_once_its_deadline_has_passed(self, session: AsyncSession, helpers: Helpers) -> None:
    summary = await learn_from_completed_sie_import(session, JOB, VOUCHERS, now_ms() - 1)
    # The vouchers exist only in this run; the suggestions can be run again.
    helpers.templates.assert_awaited_once()
    helpers.parties.assert_not_awaited()
    assert summary == {"templates": 4, "parties": None}

  async def test_suggests_parties_on_behalf_of_the_importing_user_without_a_separate_actor(self, session: AsyncSession, helpers: Helpers) -> None:
    await learn_from_completed_sie_import(session, JOB, VOUCHERS)
    helpers.parties.assert_awaited_once_with(session, COMPANY, USER)

  async def test_still_suggests_parties_when_template_learning_fails(self, session: AsyncSession, helpers: Helpers) -> None:
    helpers.templates.side_effect = refused_statement
    assert await learn_from_completed_sie_import(session, JOB, VOUCHERS) == {"templates": None, "parties": PARTIES}
    helpers.parties.assert_awaited_once()

  async def test_keeps_the_learned_templates_when_the_party_suggestions_fail(self, session: AsyncSession, helpers: Helpers) -> None:
    helpers.templates.return_value = 2
    helpers.parties.side_effect = refused_statement
    assert await learn_from_completed_sie_import(session, JOB, VOUCHERS) == {"templates": 2, "parties": None}
    assert await session.scalar(text("SELECT 1")) == 1

  @pytest.mark.parametrize("override", [{"job_state": "undone"}, {"job_state": "failed"}, {"job_kind": "duplicate_repair"}])
  async def test_learns_nothing_from_a_job_that_is_no_completed_import(self, session: AsyncSession, helpers: Helpers, override: dict[str, str]) -> None:
    summary = await learn_from_completed_sie_import(session, {**JOB, **override}, VOUCHERS)
    assert summary == {"templates": None, "parties": None, "skipped": "not_a_completed_import"}
    helpers.templates.assert_not_awaited()
    helpers.parties.assert_not_awaited()

  async def test_learns_nothing_from_an_import_without_vouchers(self, session: AsyncSession, helpers: Helpers) -> None:
    assert await learn_from_completed_sie_import(session, JOB, []) == {"templates": None, "parties": None, "skipped": "no_vouchers"}
    helpers.templates.assert_not_awaited()
    helpers.parties.assert_not_awaited()
