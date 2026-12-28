"""precheckFiscalPeriod and ensureFiscalPeriod on real rows (their cases of src/lib/import/__tests__/sie-import.test.ts, all
of sie-replace-linked-year.test.ts, and the refusals of sie-user-facing-errors.test.ts)."""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.errors import error_response
from api.common.structured_errors import get_error_entry
from api.common.user_facing import user_facing_code
from api.models.user import User
from api.sie.import_fiscal_year import SIEFiscalYearError, closed_period_refusal, ensure_sie_fiscal_period, precheck_fiscal_period
from api.sie.import_jobs import SIEJobValidationError, assert_sie_reporting_accounts
from api.tests.banking.conftest import refuse
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_fiscal_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class Years:
  """The company's fiscal_periods."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def add(self, start: str, end: str, **columns: Any) -> str:
    period = await insert_fiscal_period(
      self.session, self.user.id, self.company, period_start=date.fromisoformat(start), period_end=date.fromisoformat(end), name=f"{start} {end}"
    )
    if columns:
      changes = ", ".join(f"{column} = :{column}" for column in columns)
      await self.session.execute(text(f"UPDATE fiscal_periods SET {changes} WHERE id = :id"), {**columns, "id": period})
    return str(period)

  async def entry(self, period: str, day: str) -> UUID:
    seeded = Seeded(self.user.id, self.company, UUID(period))
    return await insert_draft_journal_entry(self.session, seeded, entry_date=date.fromisoformat(day))

  async def rows(self) -> dict[str, tuple[str, str, str | None]]:
    found = await self.session.execute(
      text("SELECT id::text, period_start::text, period_end::text, previous_period_id::text FROM fiscal_periods WHERE company_id = :c ORDER BY period_start"),
      {"c": self.company},
    )
    return {row.id: (row.period_start, row.period_end, row.previous_period_id) for row in found}

  async def precheck(self, start: str, end: str) -> dict[str, Any]:
    return await precheck_fiscal_period(self.session, self.company, start, end)

  async def ensure(self, start: str, end: str) -> str:
    return await ensure_sie_fiscal_period(self.session, self.company, start, end)

  async def creates(self, start: str, end: str) -> str:
    before = await self.rows()
    created = await self.ensure(start, end)
    assert created not in before
    assert (await self.rows())[created][:2] == (start, end)
    return created


@pytest.fixture
def years(session: AsyncSession, company: UUID, user: User) -> Years:
  return Years(session, company, user)


def answered(error: BaseException) -> tuple[int, dict[str, Any]]:
  """What the route's error envelope makes of it."""
  response = error_response(error, request_id="req-1")
  return response.status_code, json.loads(bytes(response.body))["error"]


SEEDED = ("2026-01-01", "2026-12-31")


@pytest.mark.asyncio
class TestEnsure:
  async def test_refuses_a_mid_month_start_after_an_earlier_year(self, years: Years) -> None:
    await years.add("2020-01-01", "2020-12-31")
    with pytest.raises(SIEFiscalYearError, match="kronologiskt första räkenskapsår får börja mitt i månaden"):
      await years.ensure("2026-04-16", "2026-12-31")

  async def test_refuses_an_end_that_is_not_the_last_of_the_month(self, years: Years) -> None:
    with pytest.raises(SIEFiscalYearError, match="måste sluta på månadens sista dag"):
      await years.ensure("2026-01-01", "2026-12-30")

  async def test_the_first_year_may_start_mid_month(self, years: Years) -> None:
    await years.creates("2026-04-16", "2026-12-31")

  async def test_a_first_year_imported_afterwards_may_too(self, years: Years) -> None:
    await years.add(*SEEDED)
    await years.creates("2017-07-28", "2018-12-31")

  async def test_reuses_a_year_that_contains_the_files(self, years: Years) -> None:
    existing = await years.add(*SEEDED)
    assert await years.ensure("2026-04-16", "2026-12-31") == existing
    assert list(await years.rows()) == [existing]

  async def test_refuses_a_year_that_overlaps_one_with_verifikat(self, years: Years) -> None:
    await years.entry(await years.add(*SEEDED), "2026-01-15")
    with pytest.raises(SIEFiscalYearError, match="Inställningar → Bokföring → Räkenskapsår"):
      await years.ensure("2025-03-01", "2026-02-28")

  async def test_replaces_an_empty_year_seeded_at_onboarding(self, years: Years) -> None:
    seeded = await years.add(*SEEDED)
    created = await years.creates("2025-10-20", "2026-12-31")
    assert list(await years.rows()) == [created]
    assert created != seeded

  async def test_does_not_replace_a_year_with_its_opening_balances_set(self, years: Years) -> None:
    await years.add(*SEEDED, opening_balances_set=True)
    with pytest.raises(SIEFiscalYearError, match="Inställningar → Bokföring → Räkenskapsår"):
      await years.ensure("2025-10-20", "2026-12-31")

  async def test_does_not_replace_a_locked_year(self, years: Years) -> None:
    locked = await years.add(*SEEDED)
    await years.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = CAST(:id AS uuid)"), {"id": locked})
    with pytest.raises(SIEFiscalYearError, match="överlappar men matchar inte"):
      await years.ensure("2025-10-20", "2026-12-31")

  async def test_the_year_after_it_follows_the_new_one(self, years: Years) -> None:
    successor = await years.add(*SEEDED)
    created = await years.creates("2025-01-01", "2025-12-31")
    assert (await years.rows())[successor][2] == created

  async def test_a_later_year_across_a_gap_stays_unlinked(self, years: Years) -> None:
    # The nearest link sent a company's opening balances two years forward.
    later = await years.add("2026-05-01", "2027-04-30")
    await years.creates("2024-05-01", "2025-04-30")
    assert (await years.rows())[later][2] is None

  @pytest.mark.parametrize(("previous", "linked"), [("2023", False), ("2024", True)])
  async def test_follows_only_the_year_that_ends_the_day_before(self, years: Years, previous: str, linked: bool) -> None:
    earlier = await years.add(f"{previous}-01-01", f"{previous}-12-31")
    created = await years.creates("2025-01-01", "2025-12-31")
    assert (await years.rows())[created][2] == (earlier if linked else None)


@pytest.mark.asyncio
class TestEighteenMonths:
  """BFL 3 kap.: 12 months, at most 18 for an extended or changed year."""

  async def test_twelve_are_fine(self, years: Years) -> None:
    await years.creates(*SEEDED)

  async def test_eighteen_are_the_most(self, years: Years) -> None:
    await years.creates("2025-07-01", "2026-12-31")

  async def test_nineteen_are_refused(self, years: Years) -> None:
    with pytest.raises(SIEFiscalYearError, match=r"omfattar 19 månader.*högst 18 månader \(BFL 3 kap\.\)"):
      await years.ensure("2025-06-01", "2026-12-31")

  async def test_two_years_in_one_are_refused_with_the_way_out(self, years: Years) -> None:
    with pytest.raises(SIEFiscalYearError, match=r"omfattar 24 månader.*exportera om från källsystemet med ett räkenskapsår per fil"):
      await years.ensure("2025-01-01", "2026-12-31")

  async def test_refuses_before_the_empty_year_is_deleted(self, years: Years) -> None:
    await years.add(*SEEDED)
    before = await years.rows()
    with pytest.raises(SIEFiscalYearError, match="högst 18 månader"):
      await years.ensure("2025-01-01", "2026-12-31")
    assert await years.rows() == before

  async def test_each_files_year_is_judged_on_its_own(self, years: Years) -> None:
    await years.creates(*SEEDED)
    with pytest.raises(SIEFiscalYearError, match="omfattar 24 månader"):
      await years.ensure("2024-01-01", "2025-12-31")


@pytest.mark.asyncio
class TestPrecheck:
  FILE = ("2024-06-03", "2025-08-31")

  async def test_match(self, years: Years) -> None:
    existing = await years.add(*SEEDED)
    assert await years.precheck(*SEEDED) == {"verdict": "match", "periodId": existing}

  async def test_a_klarmarkerat_year_points_at_oppna_igen(self, years: Years) -> None:
    period = await years.add(*self.FILE, is_closed=True, closed_externally=True)
    verdict = await years.precheck(*self.FILE)
    assert verdict["verdict"] == "conflict"
    assert verdict["existingPeriod"] == {"id": period, "name": "2024-06-03 2025-08-31", "periodStart": self.FILE[0], "periodEnd": self.FILE[1]}
    for part in ("avslutat i ett tidigare program", "Öppna igen", "Inställningar > Bokföring > Räkenskapsår"):
      assert part in verdict["message"]

  async def test_a_year_closed_by_a_bokslut_does_not(self, years: Years) -> None:
    period = await years.add(*self.FILE)
    closing = await years.entry(period, "2025-08-31")
    await years.session.execute(
      text("UPDATE fiscal_periods SET is_closed = true, closing_entry_id = :e WHERE id = CAST(:p AS uuid)"), {"e": closing, "p": period}
    )
    verdict = await years.precheck(*self.FILE)
    assert verdict["verdict"] == "conflict"
    assert "stängt med ett årsbokslut i Fortknox" in verdict["message"]
    assert "Öppna igen" not in verdict["message"]

  async def test_a_locked_year_points_at_las_upp(self, years: Years) -> None:
    period = await years.add(*self.FILE)
    await years.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = CAST(:p AS uuid)"), {"p": period})
    verdict = await years.precheck(*self.FILE)
    assert verdict["verdict"] == "conflict"
    assert "är låst. Lås upp det" in verdict["message"]

  async def test_create_when_nothing_overlaps(self, years: Years) -> None:
    assert await years.precheck("2025-01-01", "2025-12-31") == {"verdict": "create", "replacesEmptyPeriodId": None}

  async def test_invalid_for_nineteen_months(self, years: Years) -> None:
    verdict = await years.precheck("2024-01-01", "2025-07-31")
    assert (verdict["verdict"], "omfattar 19 månader" in verdict["message"]) == ("invalid", True)

  async def test_invalid_for_an_end_inside_a_month(self, years: Years) -> None:
    verdict = await years.precheck("2024-01-01", "2024-12-30")
    assert (verdict["verdict"], "måste sluta på månadens sista dag" in verdict["message"]) == ("invalid", True)

  async def test_invalid_for_a_mid_month_start_after_an_earlier_year(self, years: Years) -> None:
    await years.add("2020-01-01", "2020-12-31")
    verdict = await years.precheck("2026-04-16", "2026-12-31")
    assert (verdict["verdict"], "kronologiskt första räkenskapsår får börja mitt i månaden" in verdict["message"]) == ("invalid", True)

  async def test_create_names_the_empty_year_it_replaces(self, years: Years) -> None:
    seeded = await years.add(*SEEDED)
    assert await years.precheck("2025-10-20", "2026-12-31") == {"verdict": "create", "replacesEmptyPeriodId": seeded}
    assert list(await years.rows()) == [seeded]

  async def test_conflict_with_a_year_that_has_verifikat(self, years: Years) -> None:
    seeded = await years.add(*SEEDED)
    await years.entry(seeded, "2026-01-15")
    verdict = await years.precheck("2025-03-01", "2026-02-28")
    assert verdict["verdict"] == "conflict"
    assert verdict["existingPeriod"] == {"id": seeded, "name": "2026-01-01 2026-12-31", "periodStart": SEEDED[0], "periodEnd": SEEDED[1]}
    assert "2025-03-01 till 2026-02-28" in verdict["message"]
    assert "Inställningar → Bokföring → Räkenskapsår" in verdict["message"]

  async def test_conflict_with_set_opening_balances_without_reading_verifikat(self, years: Years) -> None:
    await years.add(*SEEDED, opening_balances_set=True)
    await years.session.execute(text("ALTER TABLE journal_entries RENAME TO journal_entries_hidden"))
    assert (await years.precheck("2025-10-20", "2026-12-31"))["verdict"] == "conflict"

  async def test_is_what_the_import_acts_on(self, years: Years) -> None:
    await years.entry(await years.add(*SEEDED), "2026-01-15")
    verdict = await years.precheck("2025-03-01", "2026-02-28")
    with pytest.raises(SIEFiscalYearError) as refused:
      await years.ensure("2025-03-01", "2026-02-28")
    assert str(refused.value) == verdict["message"]

  async def test_an_enskild_firmas_year_is_the_calendar_year(self, years: Years) -> None:
    await years.session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": years.company})
    verdict = await years.precheck("2025-07-01", "2026-06-30")
    assert verdict == {
      "verdict": "invalid",
      "message": "SIE-filens räkenskapsår (2025-07-01 till 2026-06-30) är inte ett kalenderår: en enskild firma har räkenskapsår till 31 december, "
      + "och bara det första får börja efter 1 januari (BFL 3 kap.). Kontrollera #RAR-raden i filen.",
    }


@pytest.mark.asyncio
class TestReplacingALinkedYear:
  """In production an empty year created by hand in front of the next one gave three 500s in a row: the next year links to
  it, and previous_period_id has no ON DELETE action."""

  FILE = ("2023-07-01", "2024-12-31")

  @staticmethod
  async def books(years: Years) -> tuple[str, str]:
    empty = await years.add("2024-01-01", "2024-12-31")
    return empty, await years.add("2025-01-01", "2025-12-31", previous_period_id=UUID(empty))

  async def test_the_next_year_follows_the_files_year_when_they_meet(self, years: Years) -> None:
    empty, following = await self.books(years)
    assert await years.precheck(*self.FILE) == {"verdict": "create", "replacesEmptyPeriodId": empty}
    created = await years.creates(*self.FILE)
    assert await years.rows() == {created: (*self.FILE, None), following: ("2025-01-01", "2025-12-31", created)}

  async def test_the_next_year_stays_unlinked_across_a_gap(self, years: Years) -> None:
    _, following = await self.books(years)
    created = await years.creates("2023-07-01", "2024-06-30")
    rows = await years.rows()
    assert list(rows) == [created, following]
    assert rows[following][2] is None

  async def test_a_year_that_cannot_go_is_a_400_that_says_what_to_do(self, years: Years) -> None:
    empty, following = await self.books(years)
    await years.session.execute(
      text(
        "INSERT INTO fiscal_period_tax_adjustments (company_id, user_id, fiscal_period_id, adjustment_type, source, source_key, description, amount) "
        + "VALUES (:c, :u, CAST(:p AS uuid), 'non_deductible_expense', 'manual', 'x', 'x', 1)"
      ),
      {"c": years.company, "u": years.user.id, "p": empty},
    )
    with pytest.raises(SIEFiscalYearError) as refused:
      await years.ensure(*self.FILE)
    status, error = answered(refused.value)
    assert (status, error["code"]) == (400, "VALIDATION_ERROR")
    assert error["message"] == (
      "Räkenskapsåret som överlappar SIE-filens räkenskapsår (2023-07-01 till 2024-12-31) är tomt men kan inte ersättas, "
      + "eftersom andra uppgifter är kopplade till det. Ändra dess datum under Inställningar > Bokföring > Räkenskapsår "
      + "till 2023-07-01 till 2024-12-31, så används det för importen, eller så att det inte längre överlappar. "
      + "Importera sedan filen på nytt."
    )
    assert list(await years.rows()) == [empty, following]

  async def test_a_second_year_the_file_overlaps_is_a_400_that_asks_for_a_new_import(self, years: Years) -> None:
    # The verdict weighs the latest overlapping year, 2024; 2023 stops the insert.
    await self.books(years)
    await years.add("2023-01-01", "2023-12-31")
    with pytest.raises(SIEFiscalYearError) as refused:
      await years.ensure(*self.FILE)
    status, error = answered(refused.value)
    assert (status, error["code"]) == (400, "VALIDATION_ERROR")
    assert error["message"] == (
      "SIE-filens räkenskapsår (2023-07-01 till 2024-12-31) överlappar ett annat räkenskapsår i Fortknox och kunde inte läggas upp. "
      + "Importera filen på nytt, så prövas den mot räkenskapsåren som de ser ut nu."
    )

  async def test_a_transient_failure_stays_retryable(self, years: Years) -> None:
    await self.books(years)
    async with refuse(years.session, "fiscal_periods", "DELETE", "canceling statement due to statement timeout", "57014"):
      with pytest.raises(Exception) as failed:
        await years.ensure(*self.FILE)
    status, error = answered(failed.value)
    assert (status, error["code"]) == (503, "TRANSIENT_ERROR")


KLARMARKERAT = {
  "id": str(uuid4()),
  "name": "2021",
  "period_start": "2021-01-01",
  "period_end": "2021-12-31",
  "is_closed": True,
  "locked_at": None,
  "closed_externally": True,
  "closing_entry_id": None,
}


@pytest.mark.asyncio
class TestRefusalsReachTheReader:
  """The refusals through the real error envelope, which once answered these with "Ett oväntat serverfel uppstod"."""

  async def test_a_klarmarkerat_year_is_a_400_with_the_reopen_sentence(self, years: Years) -> None:
    await years.add("2021-01-01", "2021-12-31", name="2021", is_closed=True, closed_externally=True)
    before = await years.rows()
    with pytest.raises(SIEFiscalYearError) as refused:
      await years.ensure("2021-01-01", "2021-12-31")
    assert user_facing_code(refused.value) == "VALIDATION_ERROR"
    expected = closed_period_refusal(KLARMARKERAT)
    assert expected is not None
    assert "Öppna igen" in expected
    status, error = answered(refused.value)
    assert (status, error["code"], error["message"], error["message_en"]) == (400, "VALIDATION_ERROR", expected, expected)
    assert await years.rows() == before

  async def test_a_locked_year_is_answered_with_the_unlock_sentence(self, years: Years) -> None:
    period = await years.add("2021-01-01", "2021-12-31", name="2021")
    await years.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = CAST(:p AS uuid)"), {"p": period})
    with pytest.raises(SIEFiscalYearError) as refused:
      await years.ensure("2021-01-01", "2021-12-31")
    status, error = answered(refused.value)
    locked = {**KLARMARKERAT, "is_closed": False, "closed_externally": False, "locked_at": "2022-03-01T00:00:00Z"}
    assert (status, error["message"]) == (400, closed_period_refusal(locked))
    assert "Lås upp" in error["message"]

  async def test_a_year_the_law_does_not_know_is_answered_with_its_own_sentence(self, years: Years) -> None:
    with pytest.raises(SIEFiscalYearError) as refused:
      await years.ensure("2025-06-01", "2026-12-31")
    status, error = answered(refused.value)
    assert (status, error["code"]) == (400, "VALIDATION_ERROR")
    assert "omfattar 19 månader" in error["message"]
    assert "högst 18 månader (BFL 3 kap.)" in error["message"]


class TestValidationErrorMarking:
  def test_the_generic_code_carries_its_sentence(self) -> None:
    sentence = "Nya SIE-importer är tillfälligt pausade. Pågående importer fortsätter."
    error = SIEJobValidationError(sentence)
    assert user_facing_code(error) == "VALIDATION_ERROR"
    status, body = answered(error)
    assert (status, body["code"], body["message"], body["message_en"]) == (400, "VALIDATION_ERROR", sentence, sentence)

  def test_an_unsupported_account_class_keeps_the_registrys_two_languages(self) -> None:
    with pytest.raises(SIEJobValidationError) as refused:
      assert_sie_reporting_accounts(["1930", "9999", "9999"])
    assert (refused.value.code, refused.value.details) == ("SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", {"account_numbers": ["9999"]})
    assert user_facing_code(refused.value) is None
    entry = get_error_entry("SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS")
    assert entry is not None
    status, body = answered(refused.value)
    assert (status, body["code"], body["message"], body["message_en"]) == (400, refused.value.code, entry.message_sv, entry.message_en)
