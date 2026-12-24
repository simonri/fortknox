"""src/lib/vat/__tests__/filing-record.test.ts."""

from typing import Any

from api.tax.deadline_config import fiscal_year_end_month_in, get_vat_deadline_for_period
from api.vat.filing_record import (
  KEEP_REFERENCE,
  VatFilingRecord,
  index_vat_filings,
  parse_vat_filing_reference,
  vat_filing_date_problem,
  vat_filing_deadline_type,
  vat_filing_key,
  vat_filing_label_fiscal_year_end_month,
  vat_filing_period_end,
  vat_filing_period_from_tax_period,
  vat_filing_period_range,
  vat_filing_tax_period,
  with_vat_filing_reference,
)


def _record(deadline_id: str, filed_on: str) -> VatFilingRecord:
  return {
    "deadline_id": deadline_id,
    "period_type": "quarterly",
    "year": 2026,
    "period": 2,
    "tax_period": "2026-Q2",
    "period_start": "2026-04-01",
    "period_end": "2026-06-30",
    "filed_on": filed_on,
    "source": "manual",
    "reference": None,
  }


class TestTaxPeriodKeyMapping:
  def test_formats_the_generator_key_for_every_cadence(self) -> None:
    assert vat_filing_tax_period("monthly", 2026, 3, 12) == "2026-03"
    assert vat_filing_tax_period("quarterly", 2026, 2, 6) == "2026-Q2"
    assert vat_filing_deadline_type("monthly") == "moms_monthly"
    assert vat_filing_deadline_type("quarterly") == "moms_quarterly"
    assert vat_filing_deadline_type("yearly") == "moms_yearly"

  def test_labels_a_yearly_period_by_the_rakenskapsar_it_names_as_the_deadline_generator_does(self) -> None:
    # Calendar räkenskapsår 2026, and the broken one 2025-07-01 - 2026-06-30: both are named by the year they end in.
    assert vat_filing_tax_period("yearly", 2026, 1, 12) == "2026"
    assert vat_filing_tax_period("yearly", 2026, 1, 6) == "2025/2026"
    # Parity with the generator's own label for the same company.
    for month in (1, 5, 7, 12):
      settings: dict[str, Any] = {
        "entity_type": "aktiebolag",
        "fiscal_year_start_month": month,
        "vat_taxable_base_over_40m": False,
        "vat_has_eu_trade": False,
        "vat_filing_method": "electronic",
      }
      deadline = get_vat_deadline_for_period("yearly", 2027, 1, settings)
      assert deadline is not None
      assert vat_filing_tax_period("yearly", 2027, 1, fiscal_year_end_month_in(2027, settings)) == deadline.period

  def test_places_the_rakenskapsar_from_the_settings_when_nothing_is_recorded_an_enskild_firma_on_the_calendar_year(self) -> None:
    assert fiscal_year_end_month_in(2026, {"entity_type": "aktiebolag", "fiscal_year_start_month": 7}) == 6
    assert fiscal_year_end_month_in(2026, {"entity_type": "aktiebolag", "fiscal_year_start_month": 1}) == 12
    # BFL 3 kap 1 §: a fysisk person keeps the calendar year.
    assert fiscal_year_end_month_in(2026, {"entity_type": "enskild_firma", "fiscal_year_start_month": 7}) == 12
    # No settings, or no start month: the column's default (January).
    assert fiscal_year_end_month_in(2026, {}) == 12
    assert fiscal_year_end_month_in(2026, {"entity_type": "aktiebolag", "fiscal_year_start_month": None}) == 12

  def test_places_a_yearly_period_on_the_recorded_year_whatever_the_settings_month_says(self) -> None:
    settings: dict[str, Any] = {
      "entity_type": "aktiebolag",
      "fiscal_year_start_month": 1,
      "fiscal_years": [{"start": "2025-07-01", "end": "2026-06-30"}],
    }
    end_month = fiscal_year_end_month_in(2026, settings)
    assert vat_filing_tax_period("yearly", 2026, 1, end_month) == "2025/2026"
    assert vat_filing_period_range("yearly", 2026, 1, end_month) == {"start": "2025-07-01", "end": "2026-06-30"}
    # The next year chains from it.
    assert vat_filing_tax_period("yearly", 2027, 1, fiscal_year_end_month_in(2027, settings)) == "2026/2027"

  def test_parses_every_cadence_and_rejects_everything_else(self) -> None:
    assert vat_filing_period_from_tax_period("2026-Q2") == {"period_type": "quarterly", "year": 2026, "period": 2}
    assert vat_filing_period_from_tax_period("2026-03") == {"period_type": "monthly", "year": 2026, "period": 3}
    # Fiscal-year labels of the yearly deadline name the year it ends in.
    assert vat_filing_period_from_tax_period("2026") == {"period_type": "yearly", "year": 2026, "period": 1}
    assert vat_filing_period_from_tax_period("2025/2026") == {"period_type": "yearly", "year": 2026, "period": 1}
    assert [vat_filing_period_from_tax_period(key) for key in ("2024/2026", "2026-13", "2026-Q5", None)] == [None] * 4

  def test_indexes_by_period_key_newest_filing_winning_a_duplicate(self) -> None:
    by_period = index_vat_filings([_record("new", "2026-08-10"), _record("old", "2026-08-01")])
    assert by_period[vat_filing_key("quarterly", 2026, 2)]["deadline_id"] == "new"
    assert len(by_period) == 1


class TestVatFilingPeriodEnd:
  def test_returns_the_last_calendar_day_of_the_period(self) -> None:
    assert vat_filing_period_end("monthly", 2028, 2, 12) == "2028-02-29"
    assert vat_filing_period_end("monthly", 2026, 12, 6) == "2026-12-31"
    assert vat_filing_period_end("quarterly", 2026, 2, 12) == "2026-06-30"
    assert vat_filing_period_end("quarterly", 2026, 4, 12) == "2026-12-31"
    assert vat_filing_period_end("yearly", 2026, 1, 12) == "2026-12-31"
    assert vat_filing_period_end("yearly", 2026, 1, 6) == "2026-06-30"
    assert vat_filing_period_end("yearly", 2028, 1, 2) == "2028-02-29"


class TestVatFilingPeriodRange:
  def test_spans_a_month_a_quarter_or_the_twelve_months_of_a_rakenskapsar(self) -> None:
    assert vat_filing_period_range("monthly", 2028, 2, 12) == {"start": "2028-02-01", "end": "2028-02-29"}
    assert vat_filing_period_range("quarterly", 2026, 4, 12) == {"start": "2026-10-01", "end": "2026-12-31"}
    assert vat_filing_period_range("yearly", 2026, 1, 12) == {"start": "2026-01-01", "end": "2026-12-31"}
    # Broken räkenskapsår ending in June 2026, and one ending in April.
    assert vat_filing_period_range("yearly", 2026, 1, 6) == {"start": "2025-07-01", "end": "2026-06-30"}
    assert vat_filing_period_range("yearly", 2027, 1, 4) == {"start": "2026-05-01", "end": "2027-04-30"}

  def test_reads_a_stored_calendar_year_label_as_a_calendar_year_whatever_the_company_says_today(self) -> None:
    assert vat_filing_label_fiscal_year_end_month("2025", 6) == 12
    assert vat_filing_label_fiscal_year_end_month("2025/2026", 6) == 6
    assert vat_filing_label_fiscal_year_end_month("2026-Q2", 6) == 6


def _problem(period_type: str, period: int, filed_on: str, end_month: int = 12) -> str | None:
  return vat_filing_date_problem({"periodType": period_type, "year": 2026, "period": period, "filedOn": filed_on}, "2026-09-17", end_month)


class TestVatFilingDateProblem:
  def test_refuses_a_period_that_is_still_running(self) -> None:
    assert _problem("quarterly", 3, "2026-09-17") == "VAT_FILING_PERIOD_NOT_ENDED"

  def test_refuses_a_filing_date_on_or_before_the_period_end(self) -> None:
    assert _problem("quarterly", 2, "2026-06-30") == "VAT_FILING_DATE_BEFORE_PERIOD_END"

  def test_refuses_a_filing_date_in_the_future(self) -> None:
    assert _problem("quarterly", 2, "2026-09-18") == "VAT_FILING_DATE_IN_FUTURE"

  def test_accepts_a_date_after_the_period_end_up_to_today(self) -> None:
    assert _problem("quarterly", 2, "2026-07-01") is None
    assert _problem("monthly", 8, "2026-09-17") is None

  def test_judges_a_broken_rakenskapsar_by_its_own_last_day_not_december(self) -> None:
    # Räkenskapsår 2025-07-01 - 2026-06-30, filed in August 2026.
    assert _problem("yearly", 1, "2026-08-20", 6) is None
    # The same key under a calendar räkenskapsår has not ended yet.
    assert _problem("yearly", 1, "2026-08-20", 12) == "VAT_FILING_PERIOD_NOT_ENDED"
    assert _problem("yearly", 1, "2026-06-30", 6) == "VAT_FILING_DATE_BEFORE_PERIOD_END"


class TestReferenceInNotes:
  def test_round_trips_a_reference_on_its_own_prefixed_line(self) -> None:
    notes = with_vat_filing_reference("Egen anteckning", "KV-123")
    assert notes == "Egen anteckning\nSkatteverkets referens: KV-123"
    assert parse_vat_filing_reference(notes) == "KV-123"

  def test_replaces_an_existing_reference_line_and_keeps_the_user_notes(self) -> None:
    assert with_vat_filing_reference("Egen anteckning\nSkatteverkets referens: OLD", "NEW") == "Egen anteckning\nSkatteverkets referens: NEW"

  def test_keeps_the_stored_reference_when_left_out_clears_it_on_none_or_blank(self) -> None:
    stored = "Skatteverkets referens: KV-1"
    assert with_vat_filing_reference(stored, KEEP_REFERENCE) == stored
    assert with_vat_filing_reference(stored, None) is None
    assert with_vat_filing_reference(stored, "   ") is None
    assert with_vat_filing_reference("Kvar", None) == "Kvar"

  def test_reads_nothing_from_notes_without_the_prefix(self) -> None:
    assert [parse_vat_filing_reference(notes) for notes in ("Kom ihåg att betala", None, "Skatteverkets referens: ")] == [None] * 3
