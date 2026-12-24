"""Port of deadline-generator.test.ts, first part: the replacement of a company's set, what survives it, and an AGI period
filed before its deadline existed. The TS's two statements for a database without replace_system_tax_deadlines have no
counterpart (tax.api.01); the cases about their order and their delete run against the function's port."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.tax.deadline_generator import (
  ANNUAL_HORIZON_DAYS,
  RECURRING_HORIZON_DAYS,
  find_settings_missing_upcoming_deadlines,
  find_settings_with_stale_upcoming_deadlines,
  get_expected_upcoming_deadline_keys,
)
from api.tests.tax.conftest import Clock, Database, utc
from api.tests.tax.deadline_generator_world import PERIOD, SETTINGS, YEARS, Row, World, by_key, changed, dated_key_of, key_of
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.asyncio

TODAY = "2026-11-17"
F_SKATT = f"f_skatt:{PERIOD}"


async def ids(db: Database, company_id: UUID) -> set[str]:
  return {str(row["id"]) for row in await db.rows("deadlines", company_id)}


@pytest_asyncio.fixture
async def old_rows(db: Database, company: UUID) -> set[str]:
  """Two pending rows the next regeneration replaces."""
  return {
    await db.system_deadline(company, "f_skatt", PERIOD, "2026-12-14"),
    await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14"),
  }


class TestTheReplacement:
  async def test_replaces_the_set_in_one_call_the_rows_the_company_and_the_window(
    self, world: World, db: Database, company: UUID, old_rows: set[str]
  ) -> None:
    rows = await world.generate(company, SETTINGS, YEARS)
    [call] = world.replacements
    assert (call["company_id"], call["from_date"], call["to_date"]) == (str(company), TODAY, "2028-12-31")
    assert rows and len(await ids(db, company)) == len(rows)
    assert not old_rows & await ids(db, company)
    # Nothing outside the function writes to the table.
    writes = [s for s in world.statements if "INSERT INTO deadlines" in s or "DELETE FROM deadlines" in s]
    assert len(writes) == 2

  async def test_a_failed_replacement_throws_and_deletes_nothing(
    self, world: World, db: Database, company: UUID, old_rows: set[str], broken_statement: Callable[[str], None]
  ) -> None:
    broken_statement("INSERT INTO deadlines")
    with pytest.raises(DBAPIError):
      async with world.session.begin_nested():
        await world.generate(company, SETTINGS, YEARS)
    assert len(world.replacements) == 1
    assert not any("DELETE FROM deadlines" in statement for statement in world.statements)
    assert await ids(db, company) == old_rows

  async def test_42883_from_inside_the_replacement_is_a_failure(
    self, world: World, db: Database, company: UUID, old_rows: set[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    execute = world.session.execute

    async def unresolved(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "DELETE FROM deadlines" in str(statement):
        return await execute(text("SELECT gen_random_uuid() = 'x'::text"))
      return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(world.session, "execute", unresolved)
    with pytest.raises(DBAPIError) as raised:
      async with world.session.begin_nested():
        await world.generate(company, SETTINGS, YEARS)
    assert getattr(raised.value.orig, "sqlstate", None) == "42883"
    assert len(world.replacements) == 1
    assert await ids(db, company) == old_rows

  async def test_inserts_replacement_rows_before_deleting_the_old_set(self, world: World, company: UUID, old_rows: set[str]) -> None:
    await world.generate(company, SETTINGS, YEARS)
    [insert] = [n for n, s in enumerate(world.statements) if "INSERT INTO deadlines" in s]
    [delete] = [n for n, s in enumerate(world.statements) if "DELETE FROM deadlines" in s]
    assert insert < delete

  async def test_excludes_the_newly_inserted_rows_from_the_delete(self, world: World, db: Database, company: UUID, old_rows: set[str]) -> None:
    rows = await world.generate(company, SETTINGS, YEARS)
    assert set(await db.deadlines(company)) == {key_of(row) for row in rows}

  async def test_deletes_the_old_rows_of_a_notice_already_past_due_not_only_the_window(self, world: World, db: Database, company: UUID) -> None:
    """crm#2084: a notice's kvarskatt is written even after its payment date, and its old row lies before the window: the
    delete must reach it, or every regeneration adds one more."""
    due = "2026-11-07"
    notice = await world.notice(company, due)
    kvarskatt = {"id": notice, "fiscal_period_name": "2025", "decision_type": "final", "payment_due_date": due}
    settings = changed(SETTINGS, tax_assessment_notices=[kvarskatt])
    outside = await db.system_deadline(company, "f_skatt", "2026-11", "2026-11-12")
    for _ in range(2):
      rows = await world.generate(company, settings)
      assert by_key(rows)[f"kvarskatt:notice:{notice}"]["due_date"] == due
    # With no years given the window ends two years ahead.
    assert (world.replacements[-1]["from_date"], world.replacements[-1]["to_date"]) == (TODAY, "2028-12-31")
    held = await db.rows("deadlines", company)
    assert [str(row["due_date"]) for row in held if row["tax_deadline_type"] == "kvarskatt"] == [due]
    assert outside in {str(row["id"]) for row in held}

  async def test_does_not_delete_existing_deadlines_when_a_row_is_refused(
    self, world: World, db: Database, company: UUID, old_rows: set[str]
  ) -> None:
    await world.session.execute(text("ALTER TABLE deadlines ADD CONSTRAINT refused CHECK (tax_deadline_type <> 'arbetsgivardeklaration')"))
    with pytest.raises(DBAPIError):
      async with world.session.begin_nested():
        await world.generate(company, SETTINGS, YEARS)
    assert await ids(db, company) == old_rows

  async def test_builds_rows_owned_by_company_id_without_a_user_id(self, world: World, db: Database, company: UUID) -> None:
    for row in await world.generate(company, SETTINGS, YEARS):
      assert (row["company_id"], row["source"], row["is_auto_generated"]) == (str(company), "system", True)
      assert "user_id" not in row
    assert {row["user_id"] for row in await db.rows("deadlines", company)} == {None}

  async def test_caps_generation_at_the_rolling_horizon(self, world: World, company: UUID) -> None:
    rows = await world.generate(company, SETTINGS, YEARS)
    recurring = {"moms_monthly", "moms_quarterly", "f_skatt", "arbetsgivardeklaration", "skatteinbetalning", "periodisk_sammanstallning"}
    assert {row["tax_deadline_type"] in recurring for row in rows} == {True, False}
    for row in rows:
      days_out = (date.fromisoformat(row["due_date"]) - date.fromisoformat(TODAY)).days
      assert days_out <= (RECURRING_HORIZON_DAYS if row["tax_deadline_type"] in recurring else ANNUAL_HORIZON_DAYS)

  async def test_does_not_replace_a_completed_future_obligation_with_a_new_pending_row(self, world: World, db: Database, company: UUID) -> None:
    await db.system_deadline(company, "f_skatt", PERIOD, "2026-12-14", is_completed=True)
    rows = await world.generate(company, SETTINGS, YEARS)
    assert F_SKATT not in by_key(rows) and "f_skatt:2027-01" in by_key(rows)

  async def test_keeps_a_manually_set_in_progress_status_on_the_replacement_row(self, world: World, db: Database, company: UUID) -> None:
    await db.system_deadline(company, "f_skatt", PERIOD, "2026-12-14", status="in_progress")
    rows = by_key(await world.generate(company, SETTINGS, YEARS))
    assert rows[F_SKATT]["status"] == "in_progress"
    assert rows["f_skatt:2027-01"]["status"] == "upcoming"

  async def test_links_a_kvarskatt_deadline_to_the_notice_that_supplied_its_exact_date(self, world: World, db: Database, company: UUID) -> None:
    due = "2026-12-17"
    notice = await world.notice(company, due, "reassessment")
    kvarskatt = {"id": notice, "fiscal_period_name": "2025", "decision_type": "reassessment", "payment_due_date": due}
    await world.generate(company, changed(SETTINGS, tax_assessment_notices=[kvarskatt]), YEARS)
    [row] = [row for row in await db.rows("deadlines", company) if row["tax_deadline_type"] == "kvarskatt"]
    assert (row["tax_period"], str(row["due_date"]), str(row["tax_assessment_notice_id"])) == (f"notice:{notice}", due, notice)


class TestWhatSurvivesRegeneration:
  """Regeneration deletes and reinserts, so anything the replacement row does not carry across is silently discarded. The
  rule: the generator owns what the statute decides (title, due date, linked report), the row owns every mark a person put
  on it (notes, clock time, priority, manually reported status)."""

  async def regenerate_with(self, world: World, company: UUID, **superseded: Any) -> tuple[Row, Row]:
    """The replacement row for the edited F-skatt obligation and one nobody touched, as stored."""
    await world.db.system_deadline(company, "f_skatt", PERIOD, "2026-12-14", **superseded)
    await world.generate(company, SETTINGS, YEARS)
    rows = by_key(await world.db.rows("deadlines", company))
    return rows[F_SKATT], rows["f_skatt:2027-01"]

  async def test_keeps_a_note(self, world: World, company: UUID) -> None:
    replaced, untouched = await self.regenerate_with(world, company, notes="Ring revisorn innan betalning")
    assert (replaced["notes"], untouched["notes"]) == ("Ring revisorn innan betalning", None)

  async def test_keeps_a_raised_priority(self, world: World, company: UUID) -> None:
    replaced, untouched = await self.regenerate_with(world, company, priority="critical")
    assert (replaced["priority"], untouched["priority"]) == ("critical", "important")

  async def test_keeps_a_due_time(self, world: World, company: UUID) -> None:
    replaced, untouched = await self.regenerate_with(world, company, due_time="09:00:00")
    assert (str(replaced["due_time"]), untouched["due_time"]) == ("09:00:00", None)

  async def test_keeps_a_customer_link(self, world: World, company: UUID) -> None:
    customer = await world.db.customer(company)
    replaced, _ = await self.regenerate_with(world, company, customer_id=customer)
    assert str(replaced["customer_id"]) == customer

  async def test_keeps_every_user_edit_at_once(self, world: World, company: UUID) -> None:
    replaced, _ = await self.regenerate_with(
      world, company, status="in_progress", notes="Underlag hos byrån", due_time="17:00:00", priority="critical"
    )
    kept = (replaced["status"], replaced["notes"], str(replaced["due_time"]), replaced["priority"])
    assert kept == ("in_progress", "Underlag hos byrån", "17:00:00", "critical")

  async def test_keeps_a_manually_reported_submitted_status_with_its_own_timestamp(self, world: World, company: UUID) -> None:
    replaced, _ = await self.regenerate_with(world, company, status="submitted", status_changed_at="2020-01-02T03:04:05Z")
    assert (replaced["status"], replaced["status_changed_at"]) == ("submitted", utc("2020-01-02T03:04:05Z"))

  async def test_recomputes_the_date_derived_statuses_instead_of_freezing_them(self, world: World, company: UUID) -> None:
    world.clock.at("2026-12-01T10:00:00Z")
    await self.regenerate_with(world, company, status="upcoming", status_changed_at="2020-01-02T03:04:05Z")
    rows = await world.db.rows("deadlines", company)
    for row in rows:
      assert row["status"] == ("action_needed" if (row["due_date"] - date(2026, 12, 1)).days <= 14 else "upcoming")
      assert row["status_changed_at"] != utc("2020-01-02T03:04:05Z")
    assert by_key(rows)[F_SKATT]["status"] == "action_needed"

  async def test_still_propagates_the_statutory_title_and_due_date_to_an_untouched_row(self, world: World, company: UUID) -> None:
    replaced, _ = await self.regenerate_with(world, company, title="En äldre rubrik", notes="behåll mig")
    assert replaced["title"] == "Betala preliminärskatt december 2026"
    # due_date must equal the schedule's own computed date; otherwise the backfill flags this company forever.
    assert dated_key_of(replaced) in get_expected_upcoming_deadline_keys(SETTINGS, YEARS)
    assert replaced["notes"] == "behåll mig"

  async def test_drops_an_obligation_the_settings_no_longer_produce_edits_and_all(self, world: World, db: Database, company: UUID) -> None:
    await db.system_deadline(company, "moms_monthly", PERIOD, "2027-02-12", notes="anteckning på en moms-deadline", priority="critical")
    await world.generate(company, changed(SETTINGS, vat_registered=False, moms_period=None), YEARS)
    held = await db.deadlines(company)
    assert held and not [key for key in held if key.startswith("moms_monthly")]

  async def test_never_inherits_user_id(self, world: World, company: UUID) -> None:
    replaced, untouched = await self.regenerate_with(world, company, notes="x", user_id=world.user.id)
    assert (replaced["user_id"], untouched["user_id"]) == (None, None)
    assert not any("user_id" in row for row in world.replacements[-1]["rows"])

  async def test_gives_every_inserted_row_the_identical_key_set(self, world: World, company: UUID) -> None:
    customer = await world.db.customer(company)
    await self.regenerate_with(world, company, notes="x", due_time="08:00:00", customer_id=customer)
    assert len({tuple(row) for row in world.replacements[-1]["rows"]}) == 1


OCTOBER = "arbetsgivardeklaration:2026-10"
NOVEMBER = "arbetsgivardeklaration:2026-11"
SIGNED = "2026-11-07T09:15:00+00:00"


class TestAnAgiPeriodFiledBeforeItsDeadlineExisted:
  """#201: a company files its AGI before it has any AGI deadline (a new company's first AGI), and the deadline the
  generator creates afterwards must not ask for a filing Skatteverket already has. Today is 9 November 2026: the October
  period is due 12 November, November's on 14 December."""

  @pytest.fixture(autouse=True)
  def on_9_november(self, clock: Clock) -> None:
    clock.at("2026-11-09T12:00:00Z")

  async def test_creates_a_period_with_a_kvittens_completed_at_the_signing_moment(self, world: World, db: Database, company: UUID) -> None:
    await world.kvittens(company)
    await world.generate(company, SETTINGS)
    row = by_key(await db.rows("deadlines", company))[OCTOBER]
    assert (str(row["due_date"]), row["is_completed"], row["status"], row["completed_at"]) == ("2026-11-12", True, "confirmed", utc(SIGNED))

  async def test_creates_an_unfiled_period_open_as_before(self, world: World, company: UUID) -> None:
    await world.kvittens(company)
    row = by_key(await world.generate(company, SETTINGS))[NOVEMBER]
    assert (row["due_date"], row["is_completed"], row["completed_at"], row["status"]) == ("2026-12-14", False, None, "upcoming")

  async def test_counts_a_submitted_or_accepted_declaration_as_filed_and_no_other_status(self, world: World, company: UUID) -> None:
    await world.declaration(company)
    await world.declaration(company, period_month=11, status="pending_signature", submitted_at=None)
    await world.declaration(company, period_month=12, status="exported", submitted_at=None)
    await world.declaration(company, period_year=2027, period_month=1, status="accepted", submitted_at="2027-01-02T08:00:00Z")
    rows = by_key(await world.generate(company, SETTINGS))
    assert (rows[OCTOBER]["is_completed"], rows[OCTOBER]["status"], rows[OCTOBER]["completed_at"]) == (True, "confirmed", SIGNED)
    assert (rows[NOVEMBER]["is_completed"], rows[NOVEMBER]["status"]) == (False, "upcoming")
    assert rows["arbetsgivardeklaration:2026-12"]["is_completed"] is False
    january = rows["arbetsgivardeklaration:2027-01"]
    assert (january["is_completed"], january["completed_at"]) == (True, "2027-01-02T08:00:00+00:00")

  async def test_keeps_the_first_filing_when_a_correction_was_filed_later(self, world: World, company: UUID) -> None:
    await world.kvittens(company, signerad_tid="2026-11-08T10:00:00Z", recorded_at="2026-11-08T10:05:00Z")
    await world.kvittens(company)
    # The declaration row holds the latest receipt: the correction's.
    await world.declaration(company, submitted_at="2026-11-08T10:00:00Z")
    assert by_key(await world.generate(company, SETTINGS))[OCTOBER]["completed_at"] == SIGNED

  async def test_uses_the_moment_the_receipt_was_read_when_skatteverket_sent_no_signing_time(self, world: World, company: UUID) -> None:
    await world.kvittens(company, signerad_tid=None)
    assert by_key(await world.generate(company, SETTINGS))[OCTOBER]["completed_at"] == "2026-11-07T12:00:00+00:00"

  async def test_completes_a_submitted_declaration_without_a_recorded_time_as_of_now(self, world: World, company: UUID) -> None:
    await world.declaration(company, submitted_at=None)
    before = datetime.now(UTC)
    row = by_key(await world.generate(company, SETTINGS))[OCTOBER]
    assert row["is_completed"] is True
    assert before <= datetime.fromisoformat(row["completed_at"]) <= datetime.now(UTC)

  async def test_does_not_count_another_companys_filing(self, world: World, company: UUID) -> None:
    [other] = await world.companies(SETTINGS)
    await world.kvittens(other)
    await world.declaration(other)
    row = by_key(await world.generate(company, SETTINGS))[OCTOBER]
    assert (row["is_completed"], row["status"]) == (False, "action_needed")

  async def test_leaves_every_other_obligation_open_the_same_periods_tax_payment_too(self, world: World, company: UUID) -> None:
    """Storföretag: the 26th filing and a separate payment deadline on the 12th for the same period. Filing the AGI does
    not pay it."""
    await world.kvittens(company)
    rows = by_key(await world.generate(company, changed(SETTINGS, vat_taxable_base_over_40m=True)))
    filed = rows.pop(OCTOBER)
    assert (filed["is_completed"], filed["due_date"]) == (True, "2026-11-26")
    assert "skatteinbetalning:2026-10" in rows
    for row in rows.values():
      assert (row["is_completed"], row["completed_at"]) == (False, None)
      assert row["status"] != "confirmed"

  async def test_replaces_an_open_row_for_a_filed_period_keeping_what_the_user_wrote_on_it(self, world: World, db: Database, company: UUID) -> None:
    await world.kvittens(company)
    await db.system_deadline(company, "arbetsgivardeklaration", "2026-10", "2026-11-12", status="in_progress", notes="Lön utbetald 25:e")
    await world.generate(company, SETTINGS)
    row = by_key(await db.rows("deadlines", company))[OCTOBER]
    assert (row["is_completed"], row["status"], row["notes"]) == (True, "confirmed", "Lön utbetald 25:e")

  async def test_still_preserves_an_already_completed_or_dismissed_row_instead_of_inserting_another(
    self, world: World, db: Database, company: UUID
  ) -> None:
    await world.kvittens(company)
    await world.kvittens(company, period_month=11)
    await db.system_deadline(company, "arbetsgivardeklaration", "2026-10", "2026-11-12", is_completed=True)
    await db.system_deadline(company, "arbetsgivardeklaration", "2026-11", "2026-12-14", dismissed_at="2026-11-02T08:00:00Z")
    assert not {OCTOBER, NOVEMBER} & set(by_key(await world.generate(company, SETTINGS)))

  async def test_gives_completed_and_open_rows_the_identical_key_set(self, world: World, company: UUID) -> None:
    await world.kvittens(company)
    rows = await world.generate(company, SETTINGS)
    assert {row["is_completed"] for row in rows} == {True, False}
    assert len({tuple(row) for row in rows}) == 1

  async def test_does_not_read_the_filing_records_for_a_company_without_agi_deadlines(self, world: World, company: UUID) -> None:
    await world.generate(company, changed(SETTINGS, pays_salaries=False))
    assert world.reads_of("agi_kvittenser") == world.reads_of("agi_declarations") == 0
    await world.generate(company, SETTINGS)
    assert world.reads_of("agi_kvittenser") == 1

  async def test_converges_the_nightly_backfill_treats_the_completed_row_as_satisfied(self, world: World, db: Database, company: UUID) -> None:
    await world.kvittens(company)
    await world.generate(company, SETTINGS)
    stored = [{**row, "company_id": str(company), "due_date": str(row["due_date"])} for row in await db.rows("deadlines", company)]
    # The completed row carries the date detection expects.
    assert (by_key(stored)[OCTOBER]["due_date"], by_key(stored)[OCTOBER]["is_completed"]) == ("2026-11-12", True)
    assert f"{OCTOBER}:2026-11-12" in get_expected_upcoming_deadline_keys(SETTINGS)
    settings_row = {**SETTINGS, "company_id": str(company), "fiscal_years": []}
    assert find_settings_missing_upcoming_deadlines([settings_row], stored) == []
    assert find_settings_with_stale_upcoming_deadlines([settings_row], stored) == []
