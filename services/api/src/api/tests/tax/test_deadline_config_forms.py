"""The yearly rules of an ideell förening and the ROT/RUT wording: port of deadline-config-forenklat-arsbokslut.test.ts,
deadline-config-ink3.test.ts and deadline-config-gron-teknik.test.ts."""

import pytest
from api.companies.entity_type import ENTITY_TYPES
from api.tax.deadline_config import get_applicable_deadline_configs
from api.tax.swedish_holidays import adjust_deadline_to_next_banking_day
from api.teams.portfolio import deadline_matches_kind
from api.tests.tax.deadline_settings_helpers import dated, forening_settings, get_config


class TestForenklatArsbokslut:
  """BFL 6 kap. 7 §."""

  config = get_config("forenklat_arsbokslut")

  def test_applies_to_the_forms_that_prepare_one_an_ideell_forening_no_other_form(self) -> None:
    assert [form for form in ENTITY_TYPES if self.config.condition(forening_settings(entity_type=form))] == ["ideell_forening"]

  def test_gives_an_ideell_forening_a_statutory_year_end_deadline(self) -> None:
    assert "forenklat_arsbokslut" in [c.type for c in get_applicable_deadline_configs(forening_settings())]

  def test_falls_on_the_last_day_of_the_sixth_month_after_the_year_end(self) -> None:
    assert [dated(d) for d in self.config.generate_dates(2027, forening_settings())] == [(2027, 5, 30, "2026")]
    # Brutet räkenskapsår 2026-07-01..2027-06-30: due 2027-12-31.
    assert [dated(d) for d in self.config.generate_dates(2027, forening_settings(fiscal_year_start_month=7))] == [(2027, 11, 31, "2026/2027")]

  def test_cites_the_paragraph_and_says_nothing_is_filed(self) -> None:
    assert "BFL 6 kap. 7 §" in self.config.description
    assert "Förenklat årsbokslut" in self.config.title_template
    assert self.config.linked_report_type is None


class TestInkomstdeklaration3:
  """Skatteverket's table for an ideell förening ("Du ska ha skickat in inkomstdeklaration 3"), valid for digital and
  paper filing alike, with no byråanstånd:

    räkenskapsår ends January-April      -> 1 December the same year
    räkenskapsår ends May-June           -> 15 January the year after
    räkenskapsår ends July-August        -> 1 April the year after
    räkenskapsår ends September-December -> 1 August the year after

  A date on a weekend or holiday moves to the next banking day: Skatteverket lists 2 August 2027 for a 2026 calendar
  year."""

  config = get_config("inkomstdeklaration_ideell_forening")

  def due_dates(self, year: int, start_month: int) -> list[tuple[str, str]]:
    """The due date the generator writes: the raw date moved to a banking day."""
    instances = self.config.generate_dates(year, forening_settings(fiscal_year_start_month=start_month))
    return [(adjust_deadline_to_next_banking_day(d.raw_date).isoformat(), d.period) for d in instances]

  def test_applies_to_the_form_whose_return_is_ink3_and_to_no_other(self) -> None:
    assert self.config.priority == "critical"
    assert self.config.linked_report_type == "ink3-declaration"
    assert self.config.skip_banking_day_adjustment is False
    assert "inkomstdeklaration_ideell_forening" in [c.type for c in get_applicable_deadline_configs(forening_settings())]
    for form in ("aktiebolag", "enskild_firma", "ekonomisk_forening"):
      assert self.config.condition(forening_settings(entity_type=form)) is False, form

  def test_a_calendar_year_2026_is_due_2_august_2027(self) -> None:
    # 1 August is a Sunday.
    assert self.due_dates(2027, 1) == [("2027-08-02", "2026")]

  @pytest.mark.parametrize(
    ("start_month", "deadline_year", "due", "period"),
    [
      (2, 2026, "2026-12-01", "2025/2026"),  # ends January 2026
      (5, 2026, "2026-12-01", "2025/2026"),  # ends April 2026
      (6, 2027, "2027-01-15", "2025/2026"),  # ends May 2026
      (7, 2027, "2027-01-15", "2025/2026"),  # ends June 2026
      (8, 2027, "2027-04-01", "2025/2026"),  # ends July 2026
      (9, 2027, "2027-04-01", "2025/2026"),  # ends August 2026
      (10, 2027, "2027-08-02", "2025/2026"),  # ends September 2026
      (1, 2027, "2027-08-02", "2026"),  # ends December 2026
    ],
  )
  def test_a_rakenskapsar_starting_in_the_month_is_due(self, start_month: int, deadline_year: int, due: str, period: str) -> None:
    assert self.due_dates(deadline_year, start_month) == [(due, period)]

  def test_counts_as_an_inkomstdeklaration_in_the_byras_client_overview_filter(self) -> None:
    assert deadline_matches_kind("inkomstdeklaration_ideell_forening", "inkomstdeklaration") is True

  def test_moves_a_weekend_date_to_the_next_banking_day(self) -> None:
    # 15 January 2028 is a Saturday.
    assert self.due_dates(2028, 7) == [("2028-01-17", "2026/2027")]


class TestRotRutBegaranCoversGronTeknik:
  def test_keeps_its_type_and_names_both_kinds_in_title_and_description(self) -> None:
    config = get_config("rot_rut_begaran")
    assert config.title_template == "Begäran om utbetalning ROT/RUT och grön teknik {periodLabel}"
    assert "grön teknik" in config.description
    assert config.priority == "critical"
