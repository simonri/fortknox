"""src/lib/vat/__tests__/filing-record-store.test.ts and filing-record-store.tool.test.ts, against real Postgres.

Accounted's unit tests queued a mocked client's answers and read the payloads and filters back; here the rows are real, so the
filters are observed by what they match, and a concurrent writer is one that acts between the store's read and its write
(`meanwhile`)."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from api.tests.vat.conftest import Filer, MakeFiler
from api.vat import filing_record_store as store
from api.vat.filing_record_store import (
  list_vat_filings,
  mark_vat_period_filed,
  preview_mark_vat_period_filed,
  preview_unmark_vat_period_filed,
  record_vat_filing_confirmed,
  unmark_vat_period_filed,
  vat_period_deadline,
  vat_period_tax_label,
)
from api.vat.filing_settings_repository import VatFilingSettingsRepository
from api.vat.repository import VatFilingRepository
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.asyncio

TODAY = "2026-09-17"
NOW = datetime(2026, 9, 8, 10, 30, 42, tzinfo=UTC)

YEAR_2026 = {"periodType": "yearly", "year": 2026, "period": 1}
Q2 = {"periodType": "quarterly", "year": 2026, "period": 2}

# Settings say January, the books say July-June, as some helårsmoms filers have it.
RECORDED = [("2024-07-01", "2025-06-30"), ("2025-07-01", "2026-06-30")]
# Räkenskapsår 2025-07-01 - 2026-06-30, helårsmoms due 2027-01-17 (moved to the next banking day, 2027-01-18).
PENDING_YEAR: dict[str, Any] = {
  "tax_deadline_type": "moms_yearly",
  "tax_period": "2025/2026",
  "status": "upcoming",
  "notes": None,
  "due_date": "2027-01-18",
}
SUBMITTED: dict[str, Any] = {"is_completed": True, "completed_at": "2026-08-10T12:00:00+00:00", "status": "submitted"}
CONFIRMED: dict[str, Any] = {"is_completed": True, "completed_at": "2026-08-11T09:00:00+00:00", "status": "confirmed"}


def _subset(actual: Any, **expected: Any) -> None:
  assert {key: actual[key] for key in expected} == expected


def _filing(period: dict[str, Any], filed_on: str, **extra: Any) -> dict[str, Any]:
  return {**period, "filedOn": filed_on, **extra}


@pytest.fixture
def meanwhile(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[], Awaitable[Any]]], None]:
  """Another writer acts right after the store's first read of the period's row."""

  def arrange(act: Callable[[], Awaitable[Any]]) -> None:
    real = VatFilingRepository.find_period_row
    pending = [act]

    async def find_period_row(self: VatFilingRepository, tax_period: str) -> Any:
      row = await real(self, tax_period)
      if pending:
        await pending.pop()()
      return row

    monkeypatch.setattr(VatFilingRepository, "find_period_row", find_period_row)

  return arrange


async def _set_deadline(filer: Filer, assignments: str) -> None:
  await filer.session.execute(text(f"UPDATE deadlines SET {assignments} WHERE company_id = :c"), {"c": filer.company_id})


class TestAStaleSettingsMonthAgainstTheRecordedRakenskapsar:
  async def test_marks_the_deadline_row_the_generator_built_under_the_recorded_years_label(self, filer: Filer) -> None:
    await filer.years(*RECORDED)
    deadline_id = await filer.deadline(**PENDING_YEAR)
    result = await mark_vat_period_filed(filer.session, filer.company_id, _filing(YEAR_2026, TODAY), today=TODAY)
    _subset(result, ok=True, created=False)
    _subset(result["record"], deadline_id=deadline_id, tax_period="2025/2026", period_start="2025-07-01", period_end="2026-06-30")
    assert (await filer.only_deadline())["is_completed"] is True

  async def test_ends_the_period_with_the_recorded_year_so_a_filing_is_not_refused_as_not_ended(self, filer: Filer) -> None:
    await filer.years(*RECORDED)
    await filer.deadline(**PENDING_YEAR)
    preview = await preview_mark_vat_period_filed(filer.session, filer.company_id, _filing(YEAR_2026, TODAY), today=TODAY)
    assert preview["ok"] is True
    _subset(preview["would_mark"], tax_period="2025/2026", period_end="2026-06-30")

  async def test_reads_the_periods_due_date_off_the_recorded_year(self, filer: Filer) -> None:
    await filer.years(*RECORDED)
    deadline = await vat_period_deadline(filer.session, filer.company_id, YEAR_2026)
    _subset(deadline, tax_period="2025/2026", period_end="2026-06-30", due_date="2027-01-18", filed=False)

  async def test_reads_the_earlier_date_for_a_year_the_nightly_job_saw_eu_trade_in(self, filer: Filer) -> None:
    await filer.years(*RECORDED)
    await filer.eu_trade("2026-06")
    _subset(await vat_period_deadline(filer.session, filer.company_id, YEAR_2026), tax_period="2025/2026", due_date="2026-08-26")

  async def test_reads_the_recorded_eu_trade_whenever_the_setting_is_not_on(self, filer: Filer) -> None:
    # The TS case left the setting null; the column is NOT NULL, so "not on" is false.
    await filer.eu_trade("2026-12")
    _subset(await vat_period_deadline(filer.session, filer.company_id, YEAR_2026), tax_period="2026", due_date="2027-02-26")

  async def test_places_the_date_by_the_setting_when_the_recorded_eu_trade_cannot_be_read(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(session: Any, company_id: Any) -> dict[str, list[str]]:
      await session.execute(text("SELECT 1 / 0"))
      return {}

    monkeypatch.setattr(store, "read_recorded_eu_trade_years", unreadable)
    await filer.years(*RECORDED)
    _subset(await vat_period_deadline(filer.session, filer.company_id, YEAR_2026), tax_period="2025/2026", due_date="2027-01-18")
    # The failed read leaves the caller's transaction usable.
    assert await filer.deadlines() == []

  @pytest.mark.parametrize(("eu_trade", "due_date"), [("2025-12", "2026-02-26"), ("2025-06", "2026-05-12")])
  async def test_keys_an_enskild_firma_by_the_calendar_year_it_declares(self, make_filer: MakeFiler, eu_trade: str, due_date: str) -> None:
    filer = await make_filer("enskild_firma")
    await filer.years(*RECORDED)
    await filer.eu_trade(eu_trade)
    _subset(await vat_period_deadline(filer.session, filer.company_id, {**YEAR_2026, "year": 2025}), tax_period="2025", due_date=due_date)

  async def test_labels_the_period_for_the_skatteverket_panel_the_same_way(self, filer: Filer) -> None:
    await filer.years(*RECORDED)
    assert await vat_period_tax_label(filer.session, filer.company_id, YEAR_2026) == "2025/2026"

  async def test_places_a_year_not_created_yet_on_the_chain_not_on_the_settings_month(self, filer: Filer) -> None:
    await filer.years(*RECORDED)
    deadline = await vat_period_deadline(filer.session, filer.company_id, {**YEAR_2026, "year": 2027})
    _subset(deadline, tax_period="2026/2027", period_start="2026-07-01", period_end="2027-06-30")

  async def test_reads_a_filed_broken_label_off_the_recorded_year(self, filer: Filer) -> None:
    await filer.years(*RECORDED)
    await filer.deadline(**{**PENDING_YEAR, **SUBMITTED})
    (record,) = await list_vat_filings(filer.session, filer.company_id)
    _subset(record, tax_period="2025/2026", period_start="2025-07-01", period_end="2026-06-30")


class TestAHelarsmomsPeriodIsTheRakenskapsarItself:
  async def test_starts_a_filed_extended_first_year_on_its_own_first_day(self, broken: Filer) -> None:
    # What filed-period-changes reads: 18 months, not the last twelve of them.
    await broken.years(("2025-03-01", "2026-08-31"))
    await broken.deadline(**{**PENDING_YEAR, **SUBMITTED})
    (record,) = await list_vat_filings(broken.session, broken.company_id)
    _subset(record, period_start="2025-03-01", period_end="2026-08-31")

  async def test_starts_a_short_first_year_on_its_own_first_day_also_under_a_calendar_label(self, filer: Filer) -> None:
    await filer.years(("2025-06-01", "2025-12-31"))
    await filer.deadline(**{**PENDING_YEAR, **SUBMITTED, "tax_period": "2025"})
    (record,) = await list_vat_filings(filer.session, filer.company_id)
    _subset(record, period_start="2025-06-01", period_end="2025-12-31")

  async def test_places_a_period_before_it_is_filed_the_same_way(self, filer: Filer) -> None:
    await filer.years(("2025-03-01", "2026-08-31"))
    _subset(await vat_period_deadline(filer.session, filer.company_id, YEAR_2026), period_start="2025-03-01", period_end="2026-08-31")

  async def test_keeps_twelve_months_when_no_year_ends_in_that_month(self, filer: Filer) -> None:
    await filer.years(("2025-03-01", "2026-08-31"))
    await filer.deadline(**{**PENDING_YEAR, **SUBMITTED, "tax_period": "2024"})
    (record,) = await list_vat_filings(filer.session, filer.company_id)
    _subset(record, period_start="2024-01-01", period_end="2024-12-31")

  async def test_leaves_the_quarters_as_they_are(self, filer: Filer) -> None:
    await filer.years(("2026-05-10", "2026-12-31"))
    _subset(await vat_period_deadline(filer.session, filer.company_id, Q2), period_start="2026-04-01", period_end="2026-06-30")


class TestAnEnskildFirmaOnRecordedBrokenYears:
  """The generator labels the form's helårsmoms by the calendar year whatever its stored years say, so the filing record has to
  find that row."""

  PERIOD = {"periodType": "yearly", "year": 2025, "period": 1}
  GENERATOR_ROW: dict[str, Any] = {**PENDING_YEAR, "tax_period": "2025", "due_date": "2026-08-17", "status": "overdue"}

  @pytest_asyncio.fixture
  async def firma(self, make_filer: MakeFiler) -> Filer:
    firma = await make_filer("enskild_firma")
    await firma.years(("2024-09-01", "2025-08-31"), ("2025-09-01", "2026-08-31"))
    return firma

  async def test_completes_the_row_the_generator_built_instead_of_adding_a_second_one(self, firma: Filer) -> None:
    await firma.deadline(**self.GENERATOR_ROW)
    result = await mark_vat_period_filed(firma.session, firma.company_id, _filing(self.PERIOD, "2026-03-01"), today=TODAY)
    _subset(result, ok=True, created=False)
    _subset(result["record"], tax_period="2025", period_end="2025-12-31")
    _subset(await firma.only_deadline(), tax_period="2025", is_completed=True)

  async def test_reads_the_period_as_filed_once_that_row_is_completed(self, firma: Filer) -> None:
    await firma.deadline(**{**self.GENERATOR_ROW, **SUBMITTED})
    _subset(await vat_period_deadline(firma.session, firma.company_id, self.PERIOD), tax_period="2025", due_date="2026-08-17", filed=True)

  async def test_finds_the_mark_again_to_undo_it(self, firma: Filer) -> None:
    deadline_id = await firma.deadline(**{**self.GENERATOR_ROW, **SUBMITTED})
    assert await unmark_vat_period_filed(firma.session, firma.company_id, self.PERIOD, today=TODAY) == {"ok": True, "deadline_id": deadline_id}

  async def test_labels_the_period_for_the_skatteverket_panel_the_same_way(self, firma: Filer) -> None:
    assert await vat_period_tax_label(firma.session, firma.company_id, self.PERIOD) == "2025"

  async def test_keeps_one_row_through_mark_mark_again_and_undo(self, firma: Filer) -> None:
    """filing-record-store.tool.test.ts."""
    await firma.deadline(**self.GENERATOR_ROW)
    for filed_on in ("2026-03-01", "2026-03-02"):
      _subset(await mark_vat_period_filed(firma.session, firma.company_id, _filing(self.PERIOD, filed_on), today=TODAY), ok=True, created=False)
    _subset(await firma.only_deadline(), tax_period="2025", is_completed=True)
    assert (await vat_period_deadline(firma.session, firma.company_id, self.PERIOD))["filed"] is True
    assert (await unmark_vat_period_filed(firma.session, firma.company_id, self.PERIOD, today=TODAY))["ok"] is True
    _subset(await firma.only_deadline(), tax_period="2025", is_completed=False)


class TestListVatFilings:
  async def test_maps_completed_moms_deadlines_of_every_cadence_to_records_with_their_dates(self, broken: Filer, make_filer: MakeFiler) -> None:
    monthly = {"tax_deadline_type": "moms_monthly", "tax_period": "2026-03", "notes": "Skatteverkets referens: KV-9"}
    yearly = {**PENDING_YEAR, **SUBMITTED}
    rows = {
      # 22:30 UTC is 00:30 the next day in Stockholm (CEST).
      "q2": await broken.deadline(**{**CONFIRMED, "completed_at": "2026-08-11T22:30:00+00:00", "notes": None}),
      "m03": await broken.deadline(**{**SUBMITTED, **monthly, "completed_at": "2026-05-10T12:00:00+00:00"}),
      "fy": await broken.deadline(**{**yearly, "completed_at": "2026-08-20T12:00:00+00:00"}),
      # Written while the company still had a calendar räkenskapsår.
      "fy_old": await broken.deadline(**{**yearly, "tax_period": "2024", "completed_at": "2025-07-01T12:00:00+00:00", "status": "confirmed"}),
    }
    # None of these is a filing: no completion instant, pending, dismissed, not moms, another company's.
    await broken.deadline(tax_period="2026-Q1", is_completed=True, status="submitted")
    await broken.deadline(tax_period="2026-Q3")
    await broken.deadline(**{**SUBMITTED, "tax_period": "2025-Q4", "dismissed_at": NOW})
    await broken.deadline(**{**SUBMITTED, "tax_period": "2026-07", "tax_deadline_type": "agi"})
    await (await make_filer()).deadline(**SUBMITTED)

    assert await list_vat_filings(broken.session, broken.company_id) == [
      {
        "deadline_id": rows["fy"],
        "period_type": "yearly",
        "year": 2026,
        "period": 1,
        "tax_period": "2025/2026",
        "period_start": "2025-07-01",
        "period_end": "2026-06-30",
        "filed_on": "2026-08-20",
        "source": "manual",
        "reference": None,
      },
      {
        "deadline_id": rows["q2"],
        "period_type": "quarterly",
        "year": 2026,
        "period": 2,
        "tax_period": "2026-Q2",
        "period_start": "2026-04-01",
        "period_end": "2026-06-30",
        "filed_on": "2026-08-12",
        "source": "skatteverket",
        "reference": None,
      },
      {
        "deadline_id": rows["m03"],
        "period_type": "monthly",
        "year": 2026,
        "period": 3,
        "tax_period": "2026-03",
        "period_start": "2026-03-01",
        "period_end": "2026-03-31",
        "filed_on": "2026-05-10",
        "source": "manual",
        "reference": "KV-9",
      },
      {
        "deadline_id": rows["fy_old"],
        "period_type": "yearly",
        "year": 2024,
        "period": 1,
        "tax_period": "2024",
        # A `YYYY` label is a calendar räkenskapsår whatever the company says today.
        "period_start": "2024-01-01",
        "period_end": "2024-12-31",
        "filed_on": "2025-07-01",
        "source": "skatteverket",
        "reference": None,
      },
    ]

  async def test_raises_on_a_query_error(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(self: VatFilingRepository) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(VatFilingRepository, "list_completed", boom)
    with pytest.raises(RuntimeError, match="boom"):
      await list_vat_filings(filer.session, filer.company_id)


class TestMarkVatPeriodFiled:
  async def test_refuses_bad_dates_before_touching_the_deadlines(self, filer: Filer) -> None:
    async def code(period: int, filed_on: str) -> Any:
      return await mark_vat_period_filed(filer.session, filer.company_id, _filing({**Q2, "period": period}, filed_on), today=TODAY)

    assert await code(3, TODAY) == {"ok": False, "code": "VAT_FILING_PERIOD_NOT_ENDED"}
    assert await code(2, "2026-06-30") == {"ok": False, "code": "VAT_FILING_DATE_BEFORE_PERIOD_END"}
    assert await code(2, "2026-09-18") == {"ok": False, "code": "VAT_FILING_DATE_IN_FUTURE"}
    assert await filer.deadlines() == []

  async def test_completes_the_existing_deadline_row_with_the_date_and_reference(self, filer: Filer) -> None:
    deadline_id = await filer.deadline()
    result = await mark_vat_period_filed(filer.session, filer.company_id, _filing(Q2, "2026-08-10", reference="KV-1"), today=TODAY)
    _subset(result, ok=True, created=False, changed=True)
    _subset(result["record"], deadline_id=deadline_id, filed_on="2026-08-10", source="manual", reference="KV-1")
    _subset(
      await filer.only_deadline(),
      is_completed=True,
      completed_at=datetime(2026, 8, 10, 12, tzinfo=UTC),
      status="submitted",
      notes="Egen anteckning\nSkatteverkets referens: KV-1",
    )

  async def test_returns_a_confirmation_that_another_writer_inserted_between_its_read_and_its_insert(self, filer: Filer, meanwhile: Any) -> None:
    meanwhile(lambda: filer.deadline(**CONFIRMED))
    result = await mark_vat_period_filed(filer.session, filer.company_id, _filing(Q2, "2026-08-10"), today=TODAY)
    _subset(result, ok=True, created=False, changed=False)
    assert result["record"]["source"] == "skatteverket"

  async def test_returns_a_confirmation_inserted_beside_the_pending_row_it_read(self, filer: Filer, meanwhile: Any) -> None:
    await filer.deadline()
    meanwhile(lambda: filer.deadline(**CONFIRMED))
    result = await mark_vat_period_filed(filer.session, filer.company_id, _filing(Q2, "2026-08-10"), today=TODAY)
    _subset(result, ok=True, created=False, changed=False)
    _subset(result["record"], source="skatteverket", filed_on="2026-08-11")

  async def test_yields_to_a_skatteverket_confirmation_that_lands_between_the_read_and_the_write(self, filer: Filer, meanwhile: Any) -> None:
    await filer.deadline()
    meanwhile(lambda: _set_deadline(filer, "is_completed = true, completed_at = '2026-08-11T09:00:00Z', status = 'confirmed'"))
    result = await mark_vat_period_filed(filer.session, filer.company_id, _filing(Q2, "2026-08-10", reference="KV-1"), today=TODAY)
    _subset(result, ok=True, created=False, changed=False)
    _subset(result["record"], source="skatteverket", filed_on="2026-08-11", reference=None)
    _subset(await filer.only_deadline(), status="confirmed", notes="Egen anteckning")

  async def test_answers_a_conflict_when_the_row_changed_under_it_for_any_other_reason(self, filer: Filer, meanwhile: Any) -> None:
    await filer.deadline()
    meanwhile(lambda: filer.session.execute(text("DELETE FROM deadlines WHERE company_id = :c"), {"c": filer.company_id}))
    result = await mark_vat_period_filed(filer.session, filer.company_id, _filing(Q2, "2026-08-10"), today=TODAY)
    assert result == {"ok": False, "code": "CONFLICT"}

  async def test_leaves_a_skatteverket_confirmed_period_untouched(self, filer: Filer) -> None:
    await filer.deadline(**CONFIRMED)
    before = await filer.only_deadline()
    result = await mark_vat_period_filed(filer.session, filer.company_id, _filing(Q2, "2026-08-10"), today=TODAY)
    _subset(result, ok=True, created=False, changed=False)
    _subset(result["record"], source="skatteverket", filed_on="2026-08-11")
    assert await filer.only_deadline() == before

  async def test_creates_the_deadline_row_the_generator_would_have_already_completed(self, filer: Filer) -> None:
    filing = _filing(Q2, "2026-08-10", userId=str(filer.user_id))
    _subset(await mark_vat_period_filed(filer.session, filer.company_id, filing, today=TODAY), ok=True, created=True, changed=True)
    row = await filer.only_deadline()
    assert row.pop("due_date").isoformat() == "2026-08-17"
    _subset(
      row,
      company_id=filer.company_id,
      user_id=filer.user_id,
      title="Momsdeklaration Q2 2026",
      deadline_type="tax",
      priority="important",
      is_completed=True,
      completed_at=datetime(2026, 8, 10, 12, tzinfo=UTC),
      source="system",
      status="submitted",
      notes=None,
      tax_deadline_type="moms_quarterly",
      tax_period="2026-Q2",
      linked_report_type="vat",
      linked_report_period={"year": 2026, "quarter": 2},
      reminder_offsets=[14, 7, 1, 0],
      is_auto_generated=True,
    )

  async def test_undoes_a_manual_mark_of_a_quarter(self, filer: Filer) -> None:
    """filing-record-store.tool.test.ts."""
    await filer.years(("2026-01-01", "2026-12-31"))
    await filer.deadline()
    _subset(await mark_vat_period_filed(filer.session, filer.company_id, _filing(Q2, "2026-08-10"), today=TODAY), ok=True, created=False)
    assert (await unmark_vat_period_filed(filer.session, filer.company_id, Q2, today=TODAY))["ok"] is True
    _subset(await filer.only_deadline(), tax_period="2026-Q2", is_completed=False)


class TestMarkVatPeriodFiledForHelarsmoms:
  """#2786."""

  async def test_finds_a_broken_rakenskapsar_by_its_deadline_label_and_completes_it(self, broken: Filer) -> None:
    deadline_id = await broken.deadline(**PENDING_YEAR)
    result = await mark_vat_period_filed(broken.session, broken.company_id, _filing(YEAR_2026, "2026-08-20", reference="KV-7"), today=TODAY)
    assert result == {
      "ok": True,
      "created": False,
      "changed": True,
      "record": {
        "deadline_id": deadline_id,
        "period_type": "yearly",
        "year": 2026,
        "period": 1,
        "tax_period": "2025/2026",
        "period_start": "2025-07-01",
        "period_end": "2026-06-30",
        "filed_on": "2026-08-20",
        "source": "manual",
        "reference": "KV-7",
      },
    }

  async def test_judges_the_date_rules_by_the_rakenskapsar_end_not_december(self, filer: Filer, make_filer: MakeFiler) -> None:
    # Under a calendar räkenskapsår the year ending 2026 is still running.
    result = await mark_vat_period_filed(filer.session, filer.company_id, _filing(YEAR_2026, "2026-08-20"), today=TODAY)
    assert result == {"ok": False, "code": "VAT_FILING_PERIOD_NOT_ENDED"}
    broken = await make_filer(fiscal_year_start_month=7)
    result = await mark_vat_period_filed(broken.session, broken.company_id, _filing(YEAR_2026, "2026-06-30"), today=TODAY)
    assert result == {"ok": False, "code": "VAT_FILING_DATE_BEFORE_PERIOD_END"}

  async def test_creates_the_moms_yearly_row_the_generator_would_have_labelled_per_rakenskapsar(self, broken: Filer) -> None:
    filing = _filing(YEAR_2026, "2026-08-20", userId=str(broken.user_id))
    _subset(await mark_vat_period_filed(broken.session, broken.company_id, filing, today=TODAY), ok=True, created=True, changed=True)
    row = await broken.only_deadline()
    # AB, räkenskapsår ending June, no EU trade, e-filed: 17 January the year after, a Sunday in 2027, so the next banking day.
    assert row.pop("due_date").isoformat() == "2027-01-18"
    _subset(
      row,
      title="Momsdeklaration 2025/2026",
      tax_deadline_type="moms_yearly",
      tax_period="2025/2026",
      linked_report_period={"startYear": 2025, "endYear": 2026},
      is_completed=True,
      status="submitted",
    )

  async def test_creates_the_row_on_the_eu_trade_date_when_the_nightly_job_saw_eu_trade_in_that_rakenskapsar(self, broken: Filer) -> None:
    await broken.eu_trade("2026-06")
    _subset(await mark_vat_period_filed(broken.session, broken.company_id, _filing(YEAR_2026, "2026-08-20"), today=TODAY), ok=True, created=True)
    row = await broken.only_deadline()
    # With EU trade: the 26th of the second month after the räkenskapsår ends.
    assert (row["tax_period"], row["due_date"].isoformat()) == ("2025/2026", "2026-08-26")

  async def test_never_relabels_a_skatteverket_confirmed_rakenskapsar(self, broken: Filer) -> None:
    await broken.deadline(**{**PENDING_YEAR, **CONFIRMED})
    before = await broken.only_deadline()
    result = await mark_vat_period_filed(broken.session, broken.company_id, _filing(YEAR_2026, "2026-08-20"), today=TODAY)
    _subset(result, ok=True, changed=False)
    assert result["record"]["source"] == "skatteverket"
    assert await broken.only_deadline() == before


class TestPreviewMarkVatPeriodFiled:
  async def test_gives_the_refusal_the_write_would_give(self, filer: Filer) -> None:
    preview = await preview_mark_vat_period_filed(filer.session, filer.company_id, _filing(YEAR_2026, "2026-08-20"), today=TODAY)
    assert preview == {"ok": False, "code": "VAT_FILING_PERIOD_NOT_ENDED"}

  async def test_describes_the_record_it_would_leave_and_writes_nothing(self, broken: Filer) -> None:
    await broken.deadline(**{**PENDING_YEAR, "notes": "Skatteverkets referens: OLD"})
    before = await broken.only_deadline()
    preview = await preview_mark_vat_period_filed(broken.session, broken.company_id, _filing(YEAR_2026, "2026-08-20"), today=TODAY)
    assert preview == {
      "ok": True,
      "would_mark": {
        "period_type": "yearly",
        "year": 2026,
        "period": 1,
        "tax_period": "2025/2026",
        "period_start": "2025-07-01",
        "period_end": "2026-06-30",
        "filed_on": "2026-08-20",
        # Omitted reference: the stored one stays.
        "reference": "OLD",
      },
      "effect": "update",
      "current": None,
    }
    assert await broken.only_deadline() == before

  async def test_says_a_confirmed_period_stays_as_it_is_and_a_missing_row_is_created(self, filer: Filer, make_filer: MakeFiler) -> None:
    await filer.deadline(**CONFIRMED)
    preview = await preview_mark_vat_period_filed(filer.session, filer.company_id, _filing(Q2, "2026-08-10", reference=None), today=TODAY)
    _subset(preview, ok=True, effect="unchanged")
    assert preview["current"]["source"] == "skatteverket"
    missing = await make_filer()
    preview = await preview_mark_vat_period_filed(missing.session, missing.company_id, _filing(Q2, "2026-08-10", reference=" KV-2 "), today=TODAY)
    _subset(preview, ok=True, effect="create", current=None)
    assert preview["would_mark"]["reference"] == "KV-2"
    assert await missing.deadlines() == []


class TestUnmarkVatPeriodFiled:
  async def test_answers_not_found_when_the_period_has_no_completed_row(self, filer: Filer) -> None:
    not_found = {"ok": False, "code": "VAT_FILING_NOT_FOUND"}
    assert await unmark_vat_period_filed(filer.session, filer.company_id, Q2, today=TODAY) == not_found
    await filer.deadline()
    assert await unmark_vat_period_filed(filer.session, filer.company_id, Q2, today=TODAY) == not_found

  async def test_refuses_to_erase_a_skatteverket_kvittens(self, filer: Filer) -> None:
    await filer.deadline(**CONFIRMED)
    before = await filer.only_deadline()
    result = await unmark_vat_period_filed(filer.session, filer.company_id, Q2, today=TODAY)
    assert result == {"ok": False, "code": "VAT_FILING_CONFIRMED_BY_SKATTEVERKET"}
    assert await filer.only_deadline() == before

  async def test_a_deadline_due_today_goes_back_to_upcoming_not_overdue(self, filer: Filer) -> None:
    await filer.deadline(**SUBMITTED)
    await unmark_vat_period_filed(filer.session, filer.company_id, Q2, today="2026-08-17")
    assert (await filer.only_deadline())["status"] == "upcoming"

  async def test_puts_a_manual_mark_back_to_pending_and_drops_the_reference_line(self, filer: Filer) -> None:
    deadline_id = await filer.deadline(**{**SUBMITTED, "notes": "Egen anteckning\nSkatteverkets referens: KV-1"})
    assert await unmark_vat_period_filed(filer.session, filer.company_id, Q2, today=TODAY) == {"ok": True, "deadline_id": deadline_id}
    # due 2026-08-17 is behind today, so straight to overdue.
    _subset(await filer.only_deadline(), is_completed=False, completed_at=None, status="overdue", notes="Egen anteckning")

  async def test_undoes_a_manual_helarsmoms_mark_found_by_its_rakenskapsar_label(self, broken: Filer) -> None:
    deadline_id = await broken.deadline(**{**PENDING_YEAR, **SUBMITTED})
    assert await unmark_vat_period_filed(broken.session, broken.company_id, YEAR_2026, today=TODAY) == {"ok": True, "deadline_id": deadline_id}
    # Due 2027-01-18, still ahead: back to upcoming.
    _subset(await broken.only_deadline(), is_completed=False, status="upcoming")

  @pytest.mark.parametrize(
    ("change", "code"),
    [
      # Confirmed in between: the refusal names the real reason.
      ("completed_at = '2026-08-11T09:00:00Z', status = 'confirmed'", "VAT_FILING_CONFIRMED_BY_SKATTEVERKET"),
      # Already un-ticked elsewhere (the deadlines page, another tab).
      ("is_completed = false, completed_at = NULL, status = 'overdue'", "VAT_FILING_NOT_FOUND"),
    ],
  )
  async def test_never_reports_success_when_the_guarded_update_matched_nothing(self, filer: Filer, meanwhile: Any, change: str, code: str) -> None:
    await filer.deadline(**SUBMITTED)
    meanwhile(lambda: _set_deadline(filer, change))
    assert await unmark_vat_period_filed(filer.session, filer.company_id, Q2, today=TODAY) == {"ok": False, "code": code}


class TestPreviewUnmarkVatPeriodFiled:
  async def test_refuses_what_the_write_refuses(self, filer: Filer) -> None:
    assert await preview_unmark_vat_period_filed(filer.session, filer.company_id, Q2) == {"ok": False, "code": "VAT_FILING_NOT_FOUND"}
    await filer.deadline(**CONFIRMED)
    result = await preview_unmark_vat_period_filed(filer.session, filer.company_id, Q2)
    assert result == {"ok": False, "code": "VAT_FILING_CONFIRMED_BY_SKATTEVERKET"}

  async def test_names_the_record_it_would_put_back_to_pending_and_writes_nothing(self, filer: Filer) -> None:
    deadline_id = await filer.deadline(**SUBMITTED)
    before = await filer.only_deadline()
    result = await preview_unmark_vat_period_filed(filer.session, filer.company_id, Q2)
    assert result["ok"] is True
    _subset(result["would_unmark"], period_type="quarterly", tax_period="2026-Q2", period_end="2026-06-30")
    _subset(result["current"], deadline_id=deadline_id, source="manual")
    assert await filer.only_deadline() == before


class TestRecordVatFilingConfirmed:
  async def test_creates_a_confirmed_row_when_the_period_predates_the_deadline_calendar(self, filer: Filer) -> None:
    result = await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW)
    _subset(result, created=True, changed=True)
    _subset(result["record"], source="skatteverket", tax_period="2026-Q2", filed_on="2026-09-08")
    row = await filer.only_deadline()
    assert row.pop("due_date").isoformat() == "2026-08-17"
    _subset(
      row,
      title="Momsdeklaration Q2 2026",
      is_completed=True,
      completed_at=NOW,
      status="confirmed",
      tax_deadline_type="moms_quarterly",
      tax_period="2026-Q2",
      linked_report_period={"year": 2026, "quarter": 2},
      user_id=None,
    )

  async def test_confirms_a_pending_row_in_place(self, filer: Filer) -> None:
    await filer.deadline()
    result = await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW)
    _subset(result, created=False, changed=True)
    assert result["record"]["source"] == "skatteverket"
    _subset(await filer.only_deadline(), is_completed=True, completed_at=NOW, status="confirmed", status_changed_at=NOW, notes="Egen anteckning")

  async def test_confirms_a_helarsmoms_period_through_the_same_path_by_its_rakenskapsar_label(self, broken: Filer) -> None:
    deadline_id = await broken.deadline(**PENDING_YEAR)
    result = await record_vat_filing_confirmed(broken.session, broken.company_id, YEAR_2026, now=NOW)
    _subset(result["record"], deadline_id=deadline_id, period_type="yearly", year=2026, tax_period="2025/2026", period_end="2026-06-30", source="skatteverket")

  async def test_upgrades_a_manual_mark_and_keeps_its_reference(self, filer: Filer) -> None:
    await filer.deadline(**{**SUBMITTED, "notes": "Skatteverkets referens: KV-1"})
    result = await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW)
    _subset(result, created=False, changed=True)
    assert result["record"]["reference"] == "KV-1"

  async def test_upgrades_a_manual_mark_without_moving_its_filed_on_date(self, filer: Filer) -> None:
    await filer.deadline(**{**SUBMITTED, "completed_at": "2026-09-03T12:00:00+00:00"})
    result = await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW)
    _subset(await filer.only_deadline(), completed_at=datetime(2026, 9, 3, 12, tzinfo=UTC), status="confirmed", status_changed_at=NOW)
    _subset(result["record"], source="skatteverket", filed_on="2026-09-03")

  async def test_leaves_an_already_confirmed_period_untouched(self, filer: Filer) -> None:
    await filer.deadline(**CONFIRMED)
    before = await filer.only_deadline()
    _subset(await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW), created=False, changed=False)
    assert await filer.only_deadline() == before

  async def test_returns_the_record_unchanged_when_another_kvittens_read_inserted_it_first(self, filer: Filer, meanwhile: Any) -> None:
    meanwhile(lambda: filer.deadline(**CONFIRMED))
    result = await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW)
    _subset(result, created=False, changed=False)
    _subset(result["record"], source="skatteverket", filed_on="2026-08-11")

  async def test_returns_a_confirmation_inserted_beside_the_pending_row_it_read(self, filer: Filer, meanwhile: Any) -> None:
    await filer.deadline()
    meanwhile(lambda: filer.deadline(**CONFIRMED))
    result = await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW)
    _subset(result, created=False, changed=False)
    _subset(result["record"], source="skatteverket", filed_on="2026-08-11")

  async def test_upgrades_a_manual_mark_that_was_inserted_between_its_read_and_its_insert(self, filer: Filer, meanwhile: Any) -> None:
    meanwhile(lambda: filer.deadline(**SUBMITTED))
    result = await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW)
    _subset(result, created=False, changed=True)
    # The user's filed-on date stays: the kvittens confirms that filing.
    _subset(result["record"], source="skatteverket", filed_on="2026-08-10")
    _subset(await filer.only_deadline(), status="confirmed", completed_at=datetime(2026, 8, 10, 12, tzinfo=UTC))

  async def test_reraises_any_other_insert_failure(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0
    insert_completed = VatFilingRepository.insert_completed

    async def counted(self: VatFilingRepository, values: Any) -> Any:
      nonlocal attempts
      attempts += 1
      return await insert_completed(self, values)

    monkeypatch.setattr(VatFilingRepository, "insert_completed", counted)
    await filer.session.execute(text("CREATE UNIQUE INDEX some_other_index ON deadlines (company_id)"))
    await filer.deadline(tax_period="2026-Q1")
    with pytest.raises(DBAPIError) as raised:
      await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW)
    assert "some_other_index" in str(raised.value)
    assert attempts == 1

  async def test_reads_the_completed_row_first_so_a_stale_pending_duplicate_never_shadows_the_record(self, filer: Filer) -> None:
    await filer.deadline(created_at=datetime(2026, 1, 1, tzinfo=UTC))
    filed = await filer.deadline(**CONFIRMED, created_at=datetime(2026, 9, 1, tzinfo=UTC))
    result = await record_vat_filing_confirmed(filer.session, filer.company_id, Q2, now=NOW)
    _subset(result, created=False, changed=False)
    assert result["record"]["deadline_id"] == filed

  async def test_raises_on_a_read_error(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(self: VatFilingSettingsRepository) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(VatFilingSettingsRepository, "get_settings", boom)
    with pytest.raises(RuntimeError, match="boom"):
      await record_vat_filing_confirmed(filer.session, filer.company_id, {"periodType": "monthly", "year": 2026, "period": 7})


class TestVatPeriodDeadline:
  async def test_answers_the_deadline_rows_due_date_and_whether_the_period_is_filed(self, filer: Filer) -> None:
    await filer.deadline(**{**SUBMITTED, "due_date": "2026-08-18"})
    deadline = await vat_period_deadline(filer.session, filer.company_id, Q2)
    _subset(deadline, tax_period="2026-Q2", period_end="2026-06-30", due_date="2026-08-18", filed=True)

  async def test_places_the_due_date_the_way_the_generator_would_when_the_company_has_no_row_on_a_banking_day(self, filer: Filer) -> None:
    # Q3 2026 is due 12 November 2026, a Thursday.
    _subset(await vat_period_deadline(filer.session, filer.company_id, {**Q2, "period": 3}), due_date="2026-11-12", filed=False)
    # July 2026 (small company) is due 12 September 2026, a Saturday: the next banking day.
    july = {"periodType": "monthly", "year": 2026, "period": 7}
    assert (await vat_period_deadline(filer.session, filer.company_id, july))["due_date"] == "2026-09-14"
