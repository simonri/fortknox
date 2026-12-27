"""src/lib/bokslut/arsredovisning/__tests__/narrative-service.test.ts, narrative-flerarsoversikt-tkr.test.ts and
profile-service.test.ts against Postgres, where the constraints, the roles and the overlapping saves are real.

The failures of a save keep their SQLSTATE: without it error_response cannot tell a constraint violation, a caller mistake, from a
broken database. The cases of a database that lacks a newer column have no counterpart: a release migrates first."""

import json
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import date
from typing import Any, cast

import pytest
import pytest_asyncio
from api.annual_report import narrative_service, repository
from api.annual_report.narrative_service import (
  MERGED_SAVE_ATTEMPTS,
  NarrativeOverrides,
  NarrativeRow,
  get_agm_decision,
  get_medelantal_override,
  get_narrative,
  list_fixed_asset_note_rows,
  save_merged_narrative,
  upsert_narrative,
)
from api.annual_report.profile_service import get_annual_report_profile, upsert_annual_report_profile
from api.bookkeeping.rows import pg_error_code
from api.common.errors import error_response
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.closing import AnnualReportProfile, ArsredovisningNarrative
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_fiscal_period, insert_user, seed_company
from sqlalchemy import delete, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ALTERNATIVE: dict[str, Any] = {"agm_disposition_outcome": "alternative_decision", "agm_disposition_decision": "Vinsten delas ut."}


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> AsyncIterator[Seeded]:
  company = await seed_company(session)
  async with as_user(session, company.user_id, company.company_id):
    yield company


async def save(session: AsyncSession, seeded: Seeded, **fields: Any) -> NarrativeRow:
  return await upsert_narrative(session, seeded.company_id, seeded.user_id, seeded.fiscal_period_id, fields)


async def answer(session: AsyncSession, seeded: Seeded, **answers: Any) -> Any:
  return await upsert_annual_report_profile(session, seeded.company_id, seeded.user_id, seeded.fiscal_period_id, answers)


async def stored(session: AsyncSession, seeded: Seeded) -> NarrativeRow | None:
  return await get_narrative(session, seeded.company_id, seeded.fiscal_period_id)


def envelope(error: BaseException) -> tuple[int, dict[str, Any], str]:
  response = error_response(error, request_id="req_test")
  body = bytes(response.body).decode()
  return response.status_code, json.loads(body)["error"], body


async def _fail(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reader: str, code: str) -> None:
  """The repository query fails in the database with this SQLSTATE."""

  async def failing(*_args: Any, **_values: Any) -> None:
    async with session.begin_nested():
      await session.execute(text(f"DO $$ BEGIN RAISE EXCEPTION 'internal error occurred' USING ERRCODE = '{code}'; END $$"))

  monkeypatch.setattr(repository, reader, failing)


class TestUpsertNarrative:
  async def test_returns_the_persisted_row(self, session: AsyncSession, seeded: Seeded) -> None:
    row = await save(session, seeded, description="Bolaget bedriver konsultverksamhet.", agm_date="2026-04-15")
    assert row["description"] == "Bolaget bedriver konsultverksamhet."
    assert row["agm_date"] == "2026-04-15"
    assert row == await stored(session, seeded)
    assert not {"user_id", "created_at"} & row.keys()

  async def test_writes_only_the_fields_it_sends(self, session: AsyncSession, seeded: Seeded) -> None:
    await save(session, seeded, description="Text.", agm_date="2026-04-15")
    row = await save(session, seeded, important_events="Händelse.", agm_date=None)
    assert (row["description"], row["important_events"], row["agm_date"]) == ("Text.", "Händelse.", None)

  async def test_a_cleared_jsonb_field_is_null_and_not_the_json_null(self, session: AsyncSession, seeded: Seeded) -> None:
    with pytest.raises(DBAPIError) as refusal:
      await save(session, seeded, note_overrides=None)
    assert pg_error_code(refusal.value) == "23502"

  async def test_a_check_violation_keeps_its_sqlstate_and_answers_400_in_swedish(self, session: AsyncSession, seeded: Seeded) -> None:
    await save(session, seeded, **ALTERNATIVE)
    with pytest.raises(DBAPIError, match="arsredovisning_narratives_agm_decision_consistency") as refusal:
      await save(session, seeded, agm_disposition_decision="   ")
    assert pg_error_code(refusal.value) == "23514"
    status, error, body = envelope(refusal.value)
    assert (status, error["code"]) == (400, "VALIDATION_ERROR")
    assert error["message"] == "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."
    assert error["details"]["pgCode"] == "23514"
    # The failing row must not reach the client.
    assert "Failing row" not in body
    # The session is usable after the refusal, and holds what was there.
    row = await stored(session, seeded)
    assert row
    assert row["agm_disposition_decision"] == "Vinsten delas ut."

  async def test_an_internal_database_failure_is_still_500(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await _fail(session, monkeypatch, "upsert_narrative", "XX000")
    with pytest.raises(DBAPIError) as failure:
      await save(session, seeded, description="x")
    status, error, _ = envelope(failure.value)
    assert (status, error["code"]) == (500, "INTERNAL_ERROR")

  @pytest.mark.parametrize("tkr", [True, False])
  async def test_saves_the_flerarsoversikt_tkr_choice_and_reads_it_back(self, session: AsyncSession, seeded: Seeded, tkr: bool) -> None:
    assert (await save(session, seeded, flerarsoversikt_tkr=tkr))["flerarsoversikt_tkr"] is tkr
    row = await stored(session, seeded)
    assert row
    assert row["flerarsoversikt_tkr"] is tkr


class TestSaveMergedNarrative:
  @staticmethod
  def _answered(row: NarrativeRow | None) -> NarrativeOverrides:
    return {"disclosure_answers": {**((row or {}).get("disclosure_answers") or {}), "fb.agare": {"applies": False}}}

  async def _save(self, session: AsyncSession, seeded: Seeded, merge: Callable[[NarrativeRow | None], NarrativeOverrides] | None = None) -> Any:
    return await save_merged_narrative(session, seeded.company_id, seeded.user_id, seeded.fiscal_period_id, merge or self._answered)

  @staticmethod
  def _other_saves(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, seeded: Seeded, answers: list[Mapping[str, Any]]) -> list[NarrativeRow | None]:
    """Another save lands after each of the first reads; the rows read are returned as they come."""
    read: list[NarrativeRow | None] = []

    async def reading(*args: Any) -> NarrativeRow | None:
      row = await get_narrative(*args)
      read.append(row)
      if len(read) <= len(answers):
        # The transaction's now() stands still, so the trigger alone would leave updated_at as it was.
        await session.execute(text("ALTER TABLE arsredovisning_narratives DISABLE TRIGGER USER"))
        await save(session, seeded, disclosure_answers=answers[len(read) - 1])
        await session.execute(
          text("UPDATE arsredovisning_narratives SET updated_at = updated_at + interval '1 microsecond' WHERE company_id = :c"), {"c": seeded.company_id}
        )
        await session.execute(text("ALTER TABLE arsredovisning_narratives ENABLE TRIGGER USER"))
      return row

    monkeypatch.setattr(narrative_service, "get_narrative", reading)
    return read

  async def test_merges_into_the_stored_answers(self, session: AsyncSession, seeded: Seeded) -> None:
    await save(session, seeded, disclosure_answers={"not.rattelse": {"applies": False}})
    row = await self._save(session, seeded)
    assert row["disclosure_answers"] == {"not.rattelse": {"applies": False}, "fb.agare": {"applies": False}}

  async def test_reads_and_merges_again_when_another_save_changed_the_row_in_between(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await save(session, seeded, disclosure_answers={})
    read = self._other_saves(monkeypatch, session, seeded, [{"fb.fortlevnad": {"applies": False}}])
    row = await self._save(session, seeded)
    # The other save's answer is kept.
    assert row["disclosure_answers"] == {"fb.fortlevnad": {"applies": False}, "fb.agare": {"applies": False}}
    assert len(read) == 2

  async def test_creates_a_missing_row(self, session: AsyncSession, seeded: Seeded) -> None:
    row = await self._save(session, seeded)
    assert row["disclosure_answers"] == {"fb.agare": {"applies": False}}
    assert row["fiscal_period_id"] == str(seeded.fiscal_period_id)

  async def test_merges_into_the_row_another_save_created_first(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    read = self._other_saves(monkeypatch, session, seeded, [{"fb.fortlevnad": {"applies": False}}])
    row = await self._save(session, seeded)
    assert row["disclosure_answers"] == {"fb.fortlevnad": {"applies": False}, "fb.agare": {"applies": False}}
    assert read[0] is None

  async def test_gives_up_after_five_attempts_that_each_met_another_save(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await save(session, seeded, disclosure_answers={})
    read = self._other_saves(monkeypatch, session, seeded, [{"fb.fortlevnad": {"applies": False}}] * MERGED_SAVE_ATTEMPTS)
    assert await self._save(session, seeded) is None
    assert len(read) == MERGED_SAVE_ATTEMPTS == 5
    # Nothing more was written.
    row = await stored(session, seeded)
    assert row
    assert row["disclosure_answers"] == {"fb.fortlevnad": {"applies": False}}

  @pytest.mark.parametrize("exists", [True, False])
  async def test_raises_any_other_error_with_its_sqlstate_without_trying_again(self, session: AsyncSession, seeded: Seeded, exists: bool) -> None:
    if exists:
      await save(session, seeded, description="Text.")
    merges: list[NarrativeRow | None] = []

    def merge(row: NarrativeRow | None) -> NarrativeOverrides:
      merges.append(row)
      return {"agm_disposition_outcome": "alternative_decision"}

    with pytest.raises(DBAPIError) as refusal:
      await self._save(session, seeded, merge)
    assert pg_error_code(refusal.value) == "23514"
    assert len(merges) == 1


class TestReadingTheNarrative:
  async def test_is_none_when_nothing_has_been_customised_yet(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await stored(session, seeded) is None
    assert await get_agm_decision(session, seeded.company_id, seeded.fiscal_period_id) is None
    assert await get_medelantal_override(session, seeded.company_id, seeded.fiscal_period_id) is None

  async def test_a_read_failure_keeps_its_sqlstate(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await _fail(session, monkeypatch, "narrative", "42501")
    with pytest.raises(DBAPIError) as failure:
      await stored(session, seeded)
    assert pg_error_code(failure.value) == "42501"
    assert envelope(failure.value)[0] == 403

  async def test_the_agm_decision_and_the_medelantal_override_of_a_period(self, session: AsyncSession, seeded: Seeded) -> None:
    await save(session, seeded, agm_date="2026-04-15", medelantal_anstallda_override=60, **ALTERNATIVE)
    assert await get_agm_decision(session, seeded.company_id, seeded.fiscal_period_id) == {"agm_date": "2026-04-15", **ALTERNATIVE}
    assert await get_medelantal_override(session, seeded.company_id, seeded.fiscal_period_id) == 60

  async def test_a_medelantal_override_that_cannot_be_read_never_blocks_the_document(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await _fail(session, monkeypatch, "medelantal_override", "XX000")
    assert await get_medelantal_override(session, seeded.company_id, seeded.fiscal_period_id) is None


class TestListFixedAssetNoteRows:
  async def test_returns_the_stated_rows_of_every_year_by_fiscal_period_normalised(self, session: AsyncSession, seeded: Seeded) -> None:
    stated = [{"ByggnaderMark": {"cost.omrakningsdifferenser": 200_000, "cost.inkop": 5}}, {}]
    next_year = {"period_start": date(2027, 1, 1), "period_end": date(2027, 12, 31)}
    periods = [seeded.fiscal_period_id, await insert_fiscal_period(session, seeded.user_id, seeded.company_id, name="2027", **next_year)]
    for period_id, rows in zip(periods, stated, strict=True):
      await upsert_narrative(session, seeded.company_id, seeded.user_id, period_id, {"fixed_asset_note_rows": rows})
    assert await list_fixed_asset_note_rows(session, seeded.company_id) == {
      str(periods[0]): {"ByggnaderMark": {"cost.omrakningsdifferenser": 200_000}},
      str(periods[1]): {},
    }

  async def test_raises_on_a_read_failure_the_note_would_open_with_the_wrong_balance(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await _fail(session, monkeypatch, "fixed_asset_note_rows", "08006")
    with pytest.raises(DBAPIError):
      await list_fixed_asset_note_rows(session, seeded.company_id)


class TestUpsertAnnualReportProfile:
  async def test_returns_the_persisted_row_and_writes_only_the_answers_it_sends(self, session: AsyncSession, seeded: Seeded) -> None:
    await answer(session, seeded, reporting_currency="SEK", auditor_firm_name="Revisionsbyrån AB", narrative_confirmed_at="2026-02-01T10:00:00Z")
    profile = await answer(session, seeded, is_in_liquidation=False)
    assert (profile["auditor_firm_name"], profile["is_in_liquidation"], profile["reporting_currency"]) == ("Revisionsbyrån AB", False, "SEK")
    assert profile["narrative_confirmed_at"].startswith("2026-02-01T10:00:00")
    assert profile == await get_annual_report_profile(session, seeded.company_id, seeded.fiscal_period_id)

  async def test_a_company_that_is_no_parent_company_has_no_group(self, session: AsyncSession, seeded: Seeded) -> None:
    await answer(session, seeded, is_parent_company=True, parent_group_size="small", prepares_consolidated_accounts=True)
    profile = await answer(session, seeded, is_parent_company=False, parent_group_size="small")
    assert (profile["is_parent_company"], profile["parent_group_size"], profile["prepares_consolidated_accounts"]) == (False, None, None)

  async def test_a_check_violation_keeps_its_sqlstate_and_answers_400_in_swedish(self, session: AsyncSession, seeded: Seeded) -> None:
    await answer(session, seeded, is_parent_company=False)
    with pytest.raises(DBAPIError, match="annual_report_profiles_parent_consistency") as refusal:
      await answer(session, seeded, parent_group_size="small")
    assert pg_error_code(refusal.value) == "23514"
    status, error, body = envelope(refusal.value)
    assert (status, error["code"]) == (400, "VALIDATION_ERROR")
    assert error["message"] == "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."
    assert error["details"]["pgCode"] == "23514"
    assert "Failing row" not in body

  @pytest.mark.parametrize("role", ["viewer", "invoicer"])
  async def test_a_member_who_may_not_write_is_refused_with_403(self, session: AsyncSession, seeded: Seeded, role: str) -> None:
    reader = await insert_user(session)
    await insert_company_member(session, seeded.company_id, reader, role)
    async with as_user(session, reader, seeded.company_id):
      with pytest.raises(Exception, match="row-level security") as refusal:
        await answer(session, seeded, reporting_currency="SEK")
    status, error, _ = envelope(refusal.value)
    assert (status, error["code"]) == (403, "FORBIDDEN")

  async def test_an_internal_database_failure_is_still_500(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await _fail(session, monkeypatch, "upsert_profile", "XX000")
    with pytest.raises(DBAPIError) as failure:
      await answer(session, seeded, reporting_currency="SEK")
    status, error, _ = envelope(failure.value)
    assert (status, error["code"]) == (500, "INTERNAL_ERROR")


class TestGetAnnualReportProfile:
  async def test_falls_back_to_the_empty_profile_when_no_row_exists(self, session: AsyncSession, seeded: Seeded) -> None:
    profile = await get_annual_report_profile(session, seeded.company_id, seeded.fiscal_period_id)
    assert (profile["company_id"], profile["fiscal_period_id"]) == (str(seeded.company_id), str(seeded.fiscal_period_id))
    assert profile["id"] is None

  async def test_a_read_failure_keeps_its_sqlstate(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await _fail(session, monkeypatch, "profile", "42501")
    with pytest.raises(DBAPIError) as failure:
      await get_annual_report_profile(session, seeded.company_id, seeded.fiscal_period_id)
    assert pg_error_code(failure.value) == "42501"
    assert envelope(failure.value)[0] == 403


async def test_another_companys_rows_are_never_read(session: AsyncSession) -> None:
  seeded, other = await seed_company(session), await seed_company(session)
  session.add(ArsredovisningNarrative(company_id=other.company_id, user_id=other.user_id, fiscal_period_id=other.fiscal_period_id, description="Annan."))
  session.add(AnnualReportProfile(company_id=other.company_id, user_id=other.user_id, fiscal_period_id=other.fiscal_period_id, is_in_liquidation=True))
  await session.flush()
  assert await get_narrative(session, seeded.company_id, other.fiscal_period_id) is None
  assert (await get_annual_report_profile(session, seeded.company_id, other.fiscal_period_id))["is_in_liquidation"] is None


async def test_a_stranger_neither_reads_nor_writes_the_companys_narrative(session: AsyncSession, seeded: Seeded) -> None:
  """The four arsredovisning_narratives policies: any member of the company, and nobody else."""
  await save(session, seeded, description="Konsult.")
  stranger, member = await insert_user(session), await insert_user(session)
  await insert_company_member(session, seeded.company_id, member, "member")
  other_year = await insert_fiscal_period(session, seeded.user_id, seeded.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")

  async with company_scope(session, stranger, seeded.company_id):
    assert await stored(session, seeded) is None
    changed = await session.execute(update(ArsredovisningNarrative).values(description="Annat."))
    removed = await session.execute(delete(ArsredovisningNarrative))
    assert (cast(Any, changed).rowcount, cast(Any, removed).rowcount) == (0, 0)
    with pytest.raises(CrossTenantWriteError):
      async with session.begin_nested():
        session.add(ArsredovisningNarrative(company_id=seeded.company_id, user_id=stranger, fiscal_period_id=other_year))
        await session.flush()

  async with company_scope(session, member, seeded.company_id):
    row = await upsert_narrative(session, seeded.company_id, member, seeded.fiscal_period_id, {"description": "Bygg."})
    assert row["description"] == "Bygg."
    await upsert_narrative(session, seeded.company_id, member, other_year, {"description": "Första året."})
    removed = await session.execute(delete(ArsredovisningNarrative).where(ArsredovisningNarrative.fiscal_period_id == other_year))
    assert cast(Any, removed).rowcount == 1
