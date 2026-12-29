"""The review of an SIE import from before tracked jobs (port of src/lib/import/__tests__/sie-legacy-recovery.test.ts)."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.sie.legacy_recovery import SIETrackedJobError, assess_legacy_sie_import, legacy_sie_next_step
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def legacy_import(session: AsyncSession, s: Seeded, **values: Any) -> UUID:
  row = {
    "id": uuid4(),
    "company_id": s.company_id,
    "user_id": s.user_id,
    "filename": "old.se",
    "file_hash": "h",
    "sie_type": 4,
    "status": "failed",
    "fiscal_period_id": s.fiscal_period_id,
    "fiscal_year_start": date(2026, 1, 1),
    "fiscal_year_end": date(2026, 12, 31),
    **values,
  }
  await session.execute(text(f"INSERT INTO sie_imports ({', '.join(row)}) VALUES ({', '.join(f':{column}' for column in row)})"), row)
  return row["id"]


async def assess(session: AsyncSession, s: Seeded, import_id: UUID) -> dict[str, Any]:
  found = await assess_legacy_sie_import(session, s.company_id, str(import_id))
  assert found is not None
  return found


@pytest.mark.asyncio
class TestAssessment:
  async def test_a_missing_or_another_companys_import_has_none(self, session: AsyncSession) -> None:
    s, other = await seed_company(session), await seed_company(session)
    assert await assess_legacy_sie_import(session, s.company_id, str(uuid4())) is None
    assert await assess_legacy_sie_import(session, s.company_id, str(await legacy_import(session, other))) is None

  async def test_a_tracked_job_stays_on_its_own_path(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    import_id = await legacy_import(session, s, job_state="failed", job_phase="prepare")
    with pytest.raises(SIETrackedJobError) as refused:
      await assess(session, s, import_id)
    assert refused.value.code == "CONFLICT"

  @pytest.mark.parametrize("status", ["failed", "pending", "mapped", "completed", "undone", "replaced", "timed_out"])
  async def test_no_status_proves_who_owns_the_vouchers_or_authorizes_a_repair(self, session: AsyncSession, status: str) -> None:
    s, other = await seed_company(session), await seed_company(session)
    # Rows older than the two constraints.
    await session.execute(text("ALTER TABLE sie_imports DROP CONSTRAINT sie_imports_status_check, DROP CONSTRAINT sie_imports_in_progress_needs_job"))
    import_id = await legacy_import(session, s, status=status)
    await insert_posted_journal_entry(session, s, voucher_number=1, source_type="import")
    await insert_posted_journal_entry(session, s, voucher_number=2, source_type="manual")
    await insert_draft_journal_entry(session, s, source_type="opening_balance")
    await insert_posted_journal_entry(session, other, voucher_number=1, source_type="import")
    result = await assess(session, s, import_id)
    assert (result["status"], result["periodResolution"], result["hasArchiveReference"]) == (status, "linked", False)
    assert result["entries"] == {"all": 3, "posted": 2, "importOrOpening": 2}
    assert result.keys() == {"importId", "status", "hasArchiveReference", "periodResolution", "period", "companyLock", "entries", "assessedAt"}

  async def test_without_a_period_id_only_the_exact_dates_find_the_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    result = await assess(session, s, await legacy_import(session, s, fiscal_period_id=None))
    assert (result["periodResolution"], result["period"]["id"], result["entries"]["all"]) == ("exact_dates", str(s.fiscal_period_id), 0)
    result = await assess(session, s, await legacy_import(session, s, fiscal_period_id=None, fiscal_year_end=date(2026, 11, 30)))
    assert [result[key] for key in ("periodResolution", "period", "entries")] == ["missing", None, None]

  async def test_two_years_of_the_same_dates_are_not_chosen_between(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    import_id = await legacy_import(session, s, fiscal_period_id=None)
    # The schema refuses the state now.
    constraints = ("fiscal_periods_company_id_period_start_period_end_key", "no_overlapping_fiscal_periods")
    await session.execute(text("ALTER TABLE fiscal_periods " + ", ".join(f"DROP CONSTRAINT {name}" for name in constraints)))
    await session.execute(text("ALTER TABLE fiscal_periods DISABLE TRIGGER USER"))
    await insert_fiscal_period(session, s.user_id, s.company_id)
    result = await assess(session, s, import_id)
    assert [result[key] for key in ("periodResolution", "period", "entries")] == ["ambiguous", None, None]

  async def test_does_not_fall_back_to_the_dates_when_the_saved_id_finds_no_year(self, session: AsyncSession) -> None:
    s, other = await seed_company(session), await seed_company(session)
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    import_id = await legacy_import(session, s, fiscal_period_id=other.fiscal_period_id)
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    result = await assess(session, s, import_id)
    assert (result["periodResolution"], result["entries"]) == ("missing", None)

  async def test_chooses_no_year_when_the_saved_id_contradicts_the_dates(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    result = await assess(session, s, await legacy_import(session, s, fiscal_year_end=date(2027, 6, 30)))
    assert [result[key] for key in ("periodResolution", "period", "entries")] == ["conflicting", None, None]

  async def test_does_not_guess_from_half_a_date_range(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    result = await assess(session, s, await legacy_import(session, s, fiscal_period_id=None, fiscal_year_end=None))
    assert (result["periodResolution"], result["entries"]) == ("missing", None)

  async def test_locks_and_holds_are_told_as_they_are(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    import_id = await legacy_import(session, s, file_storage_path="archived.se")
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-08-31')"),
      {"u": s.user_id, "c": s.company_id},
    )
    held = {"p": s.fiscal_period_id, "i": import_id}
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now(), locked_at = '2026-09-01', import_hold = :i WHERE id = :p"), held)
    result = await assess(session, s, import_id)
    assert result["hasArchiveReference"] is True
    assert (result["period"]["is_closed"], result["period"]["import_hold"]) == (True, str(import_id))
    assert result["period"]["locked_at"].startswith("2026-09-01")
    assert result["companyLock"] == {"known": True, "through": "2026-08-31"}

  async def test_missing_settings_are_not_proof_of_no_lock(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    result = await assess(session, s, await legacy_import(session, s))
    assert result["companyLock"] == {"known": False, "through": None}

  @pytest.mark.parametrize("table", ["sie_imports", "fiscal_periods", "company_settings", "journal_entries"])
  async def test_a_read_that_fails_fails_the_review(self, session: AsyncSession, table: str) -> None:
    s = await seed_company(session)
    import_id = await legacy_import(session, s)
    await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_hidden"))
    with pytest.raises(Exception, match=f'relation "{table}" does not exist'):
      await assess(session, s, import_id)


class TestNextStep:
  """#2566."""

  PERIOD = {"id": "period-1", "period_start": "2026-01-01", "period_end": "2026-12-31", "is_closed": False, "locked_at": None, "import_hold": None}
  OPEN = {"period": PERIOD, "companyLock": {"known": True, "through": None}}

  @pytest.mark.parametrize("through", [None, "2025-12-31"])
  def test_an_open_year_can_be_reset(self, through: str | None) -> None:
    assert legacy_sie_next_step({**self.OPEN, "companyLock": {"known": True, "through": through}}) == "reset_year"

  @pytest.mark.parametrize(
    "changed",
    [
      {"period": None},
      {"period": {**PERIOD, "is_closed": True}},
      {"period": {**PERIOD, "locked_at": "2026-09-01T00:00:00Z"}},
      {"period": {**PERIOD, "import_hold": "job-1"}},
      {"companyLock": {"known": True, "through": "2026-01-01"}},
      {"companyLock": {"known": False, "through": None}},
    ],
  )
  def test_any_other_year_is_for_support(self, changed: dict[str, Any]) -> None:
    assert legacy_sie_next_step({**self.OPEN, **changed}) == "support"
