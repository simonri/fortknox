"""The deadline schedule config by config: port of deadline-config.test.ts. Dates are (year, 0-indexed month, day)."""

from typing import Any

import pytest
from api.tax.deadline_config import TAX_DEADLINE_CONFIGS, CompanySettingsForDeadlines, DeadlineInstance, get_agi_payment_due_date
from api.tests.tax.deadline_settings_helpers import dated, get_config, make_settings, ymd


def periods(instances: list[DeadlineInstance]) -> list[str]:
  return [instance.period for instance in instances]


class TestVatFilingDeadlines:
  def test_the_second_following_month_for_monthly_filers_at_or_below_40_million(self) -> None:
    dates = get_config("moms_monthly").generate_dates(2026, make_settings(moms_period="monthly"))
    assert dated(dates[0]) == (2026, 2, 12, "2026-01")
    assert dated(dates[10]) == (2027, 0, 17, "2026-11")

  def test_the_following_month_for_monthly_filers_above_40_million(self) -> None:
    dates = get_config("moms_monthly").generate_dates(2026, make_settings(moms_period="monthly", vat_taxable_base_over_40m=True))
    assert dated(dates[0]) == (2026, 1, 26, "2026-01")
    # The raw date stays the 26th even in December; the generator's banking-day adjustment moves annandag jul to
    # Skatteverket's published 27th.
    assert dated(dates[10]) == (2026, 11, 26, "2026-11")

  def test_may_august_november_and_february_for_quarterly_vat(self) -> None:
    dates = get_config("moms_quarterly").generate_dates(2026, make_settings())
    assert [ymd(d) for d in dates] == [(2026, 4, 12), (2026, 7, 17), (2026, 10, 12), (2027, 1, 12)]

  def test_the_entity_eu_trade_and_filing_method_rules_for_yearly_vat(self) -> None:
    def first(**overrides: Any) -> tuple[int, int, int, str]:
      return dated(get_config("moms_yearly").generate_dates(2027, make_settings(moms_period="yearly", **overrides))[0])

    assert first(entity_type="enskild_firma") == (2027, 4, 12, "2026")
    assert first(entity_type="enskild_firma", vat_has_eu_trade=True) == (2027, 1, 26, "2026")
    assert first(vat_filing_method="paper") == (2027, 6, 12, "2026")

  def test_an_ideell_forening_has_the_juridisk_person_helarsmoms_schedule_same_as_an_ab(self) -> None:
    def dates(entity_type: str, **overrides: Any) -> list[DeadlineInstance]:
      return get_config("moms_yearly").generate_dates(2027, make_settings(entity_type=entity_type, moms_period="yearly", **overrides))

    forening = dates("ideell_forening", vat_filing_method="paper")
    assert len(forening) == len(dates("aktiebolag", vat_filing_method="paper"))
    assert dated(forening[0]) == (2027, 6, 12, "2026")
    # A broken fiscal year is honoured (a förening is not calendar-locked).
    assert dates("ideell_forening", fiscal_year_start_month=7)[0] == dates("aktiebolag", fiscal_year_start_month=7)[0]


class TestMonthlyTaxAndEmployerDeadlines:
  f_skatt = get_config("f_skatt")
  agi = get_config("arbetsgivardeklaration")

  def test_preliminary_tax_deadlines_only_when_an_amount_is_debited(self) -> None:
    # F-skatt approval alone carries no payment obligation.
    assert self.f_skatt.condition(make_settings(preliminary_tax_monthly=None)) is False
    assert self.f_skatt.condition(make_settings(preliminary_tax_monthly=0)) is False
    assert self.f_skatt.condition(make_settings(preliminary_tax_monthly=2500)) is True
    # The debited amount governs even without F-skatt approval (SA-skatt).
    assert self.f_skatt.condition(make_settings(f_skatt=False, preliminary_tax_monthly=2500)) is True

  def test_the_12th_for_preliminary_tax_except_january_and_august(self) -> None:
    dates = self.f_skatt.generate_dates(2026, make_settings())
    assert (dates[0].day, dates[1].day, dates[7].day) == (17, 12, 17)

  def test_starts_preliminary_tax_in_the_month_of_the_first_forfallodag_never_before_it(self) -> None:
    first = make_settings(preliminary_tax_monthly=2500, preliminary_tax_first_due_date="2026-09-14")
    # The month of the date is the first row, whatever day was typed.
    dates = self.f_skatt.generate_dates(2026, first)
    assert periods(dates) == ["2026-09", "2026-10", "2026-11", "2026-12"]
    assert dates[0].day == 12
    # A later year is whole; an earlier year has nothing.
    assert len(self.f_skatt.generate_dates(2027, first)) == 12
    assert self.f_skatt.generate_dates(2025, first) == []
    # No date: every month, as before.
    assert len(self.f_skatt.generate_dates(2026, make_settings(preliminary_tax_first_due_date=None))) == 12

  def test_keeps_the_12th_in_august_for_storforetag_preliminary_tax(self) -> None:
    dates = self.f_skatt.generate_dates(2026, make_settings(moms_period="monthly", vat_taxable_base_over_40m=True))
    assert (dates[0].day, dates[7].day) == (17, 12)

  def test_gates_agi_on_employer_registration_with_pays_salaries_as_legacy_fallback(self) -> None:
    # Never attested: fall back to pays_salaries.
    assert self.agi.condition(make_settings(pays_salaries=True)) is True
    assert self.agi.condition(make_settings(pays_salaries=False)) is False
    # Attested registration wins over pays_salaries in both directions: a registered employer must file monthly even
    # with zero salaries.
    assert self.agi.condition(make_settings(employer_registered=True)) is True
    assert self.agi.condition(make_settings(employer_registered=False, pays_salaries=True)) is False

  def test_an_active_salaried_employee_counts_as_an_employer_while_neither_flag_is_attested(self) -> None:
    assert self.agi.condition(make_settings(salaried_employee_since="2026-03-01")) is True
    assert self.agi.condition(make_settings(salaried_employee_since=None)) is False
    # Unresolved evidence is no evidence.
    assert self.agi.condition(make_settings()) is False
    # An explicit "not registered" stays the user's answer.
    assert self.agi.condition(make_settings(employer_registered=False, salaried_employee_since="2026-03-01")) is False

  def test_starts_employee_derived_agi_rows_at_the_first_employment_month(self) -> None:
    derived = self.agi.generate_dates(2026, make_settings(salaried_employee_since="2026-05-20"))
    assert periods(derived) == [f"2026-{month:02d}" for month in range(5, 13)]
    # Not a year at all before the employment starts.
    assert self.agi.generate_dates(2026, make_settings(salaried_employee_since="2027-01-15")) == []
    # An attested flag files every month, whatever the employees say.
    for attested in ({"employer_registered": True}, {"pays_salaries": True}):
      assert len(self.agi.generate_dates(2026, make_settings(**attested, salaried_employee_since="2026-05-20"))) == 12

  def test_only_the_december_period_agi_row_for_seasonal_employers(self) -> None:
    dates = self.agi.generate_dates(2026, make_settings(employer_registered=True, employer_seasonal=True))
    # December period, declared 17 January the following year.
    assert [dated(d) for d in dates] == [(2027, 0, 17, "2026-12")]

  def test_the_26th_for_agi_when_the_vat_taxable_base_is_above_40_million(self) -> None:
    dates = self.agi.generate_dates(2026, make_settings(pays_salaries=True, vat_taxable_base_over_40m=True))
    assert [d.day for d in dates] == [26] * 12

  def test_keeps_the_12th_for_agi_when_the_employer_does_not_report_vat(self) -> None:
    dates = self.agi.generate_dates(2026, make_settings(pays_salaries=True, vat_registered=False, vat_taxable_base_over_40m=True))
    assert dates[1].day == 12
    assert dates[11].day == 17  # December salaries are declared 17 January


class TestStorforetagTaxPaymentDeadline:
  config = get_config("skatteinbetalning")

  def test_applies_only_to_employers_reporting_vat_above_40_million(self) -> None:
    def applies(**overrides: Any) -> bool:
      return self.config.condition(make_settings(**overrides))

    assert applies(pays_salaries=True) is False
    assert applies(vat_taxable_base_over_40m=True) is False
    assert applies(pays_salaries=True, vat_taxable_base_over_40m=True, vat_registered=False) is False
    assert applies(pays_salaries=True, vat_taxable_base_over_40m=True) is True
    # Same registration gate as AGI: attested registration wins.
    assert applies(employer_registered=True, vat_taxable_base_over_40m=True) is True
    assert applies(employer_registered=False, pays_salaries=True, vat_taxable_base_over_40m=True) is False
    # And the same employee evidence, from the same first month.
    derived = make_settings(salaried_employee_since="2026-11-03", vat_taxable_base_over_40m=True)
    assert self.config.condition(derived) is True
    assert periods(self.config.generate_dates(2026, derived)) == ["2026-11", "2026-12"]

  def test_is_due_the_12th_of_the_following_month_the_17th_in_january(self) -> None:
    dates = self.config.generate_dates(2026, make_settings(pays_salaries=True, vat_taxable_base_over_40m=True))
    assert len(dates) == 12
    assert dated(dates[0]) == (2026, 1, 12, "2026-01")
    assert dated(dates[6]) == (2026, 7, 12, "2026-07")
    assert dated(dates[11]) == (2027, 0, 17, "2026-12")


class TestPeriodicEuSalesListDeadlines:
  config = get_config("periodisk_sammanstallning")

  def test_is_only_applicable_when_explicitly_enabled(self) -> None:
    assert self.config.condition(make_settings()) is False
    assert self.config.condition(make_settings(periodisk_sammanstallning_enabled=True)) is True

  def test_the_25th_monthly_for_electronic_filing(self) -> None:
    dates = self.config.generate_dates(2026, make_settings(periodisk_sammanstallning_enabled=True))
    assert len(dates) == 12
    assert dated(dates[0]) == (2026, 1, 25, "2026-01")

  def test_the_20th_quarterly_for_paper_filing(self) -> None:
    filing = {"periodisk_sammanstallning_period": "quarterly", "periodisk_sammanstallning_filing_method": "paper"}
    dates = self.config.generate_dates(2026, make_settings(periodisk_sammanstallning_enabled=True, **filing))
    assert len(dates) == 4
    assert dated(dates[0]) == (2026, 3, 20, "2026-Q1")


class TestKontrolluppgifter:
  """31 January (SFL 24 kap. 1 §)."""

  config = get_config("kontrolluppgifter")

  def test_is_only_applicable_when_explicitly_enabled(self) -> None:
    assert self.config.condition(make_settings()) is False
    assert self.config.condition(make_settings(kontrolluppgifter_enabled=True)) is True

  def test_is_due_31_january_for_the_previous_income_year(self) -> None:
    dates = self.config.generate_dates(2027, make_settings(kontrolluppgifter_enabled=True))
    assert [(*dated(d), d.period_label) for d in dates] == [(2027, 0, 31, "2026", "2026")]

  def test_follows_the_calendar_income_year_even_for_broken_fiscal_years(self) -> None:
    # KU reporting follows the income year (SFL 24 kap.), never the räkenskapsår: a broken one must not shift the period.
    dates = self.config.generate_dates(2027, make_settings(kontrolluppgifter_enabled=True, fiscal_year_start_month=7))
    assert dated(dates[0]) == (2027, 0, 31, "2026")


class TestRotRutBegaran:
  """31 January after the payment year (Lag 2009:194 8 §)."""

  config = get_config("rot_rut_begaran")

  def test_is_only_applicable_when_explicitly_enabled(self) -> None:
    assert self.config.condition(make_settings()) is False
    assert self.config.condition(make_settings(rot_rut_enabled=True)) is True

  def test_a_31_january_row_only_for_years_with_rot_rut_payments(self) -> None:
    settings = make_settings(rot_rut_enabled=True, rot_rut_payment_years=[2026])
    assert self.config.generate_dates(2027, settings) == [DeadlineInstance(day=31, month=0, year=2027, period="2026", period_label="2026")]
    # No payments in 2027: no row for the 2028 deadline year.
    assert self.config.generate_dates(2028, settings) == []

  def test_nothing_when_payment_years_are_unknown(self) -> None:
    # Backfill detection passes settings without the derived field: the deadline must never be "expected" there, or the
    # nightly job would regenerate (and status-reset) the company every day.
    assert self.config.generate_dates(2027, make_settings(rot_rut_enabled=True)) == []


class TestLongTailOptInDeadlines:
  def test_kvarskatt_copies_the_exact_notice_date_and_never_applies_a_banking_day_shift(self) -> None:
    config = get_config("kvarskatt")
    notice = {"id": "notice-1", "fiscal_period_name": "2029", "decision_type": "final", "payment_due_date": "2030-03-31"}
    settings = make_settings(tax_assessment_notices=[notice])
    assert config.condition(settings) is True
    assert config.skip_banking_day_adjustment is True
    assert config.generate_dates(2030, settings) == [
      DeadlineInstance(day=31, month=2, year=2030, period="notice:notice-1", period_label="slutskattebesked, 2029", tax_assessment_notice_id="notice-1")
    ]

  def test_oss_quarterly_last_day_of_the_month_after_the_quarter_opt_in_no_banking_day_shift(self) -> None:
    config = get_config("oss_quarterly")
    assert config.condition(make_settings()) is False
    assert config.condition(make_settings(oss_enabled=True)) is True
    # Requires VAT registration.
    assert config.condition(make_settings(oss_enabled=True, vat_registered=False)) is False
    assert config.skip_banking_day_adjustment is True
    dates = config.generate_dates(2030, make_settings(oss_enabled=True))
    assert [ymd(d) for d in dates] == [(2030, 3, 30), (2030, 6, 31), (2030, 9, 31), (2031, 0, 31)]

  def test_ioss_opt_in_alone_controls_the_deadline(self) -> None:
    # Art. 369s does not require Swedish VAT registration.
    config = get_config("ioss_monthly")
    assert config.condition(make_settings(ioss_enabled=True, vat_registered=False)) is True
    assert config.condition(make_settings(ioss_enabled=False)) is False

  def test_ioss_monthly_last_day_of_the_following_month_no_banking_day_shift(self) -> None:
    config = get_config("ioss_monthly")
    assert config.skip_banking_day_adjustment is True
    dates = config.generate_dates(2030, make_settings(ioss_enabled=True))
    assert len(dates) == 12
    # February 2030: due 31 March 2030 (a Sunday: the EU deadline stands).
    assert dated(dates[1]) == (2030, 2, 31, "2030-02")
    assert dated(dates[11]) == (2031, 0, 31, "2030-12")

  def test_intrastat_10th_banking_day_of_the_month_after_the_reference_month(self) -> None:
    dates = get_config("intrastat_monthly").generate_dates(2030, make_settings(intrastat_enabled=True))
    # January 2030: February 2030's banking days are 1, 4, 5, 6, 7, 8, 11, 12, 13, 14.
    assert dated(dates[0]) == (2030, 1, 14, "2030-01")

  def test_punktskatt_ordinary_skattedeklaration_schedule(self) -> None:
    config = get_config("punktskatt_monthly")
    assert config.condition(make_settings(punktskatt_enabled=True, vat_registered=False)) is True
    dates = config.generate_dates(2030, make_settings(punktskatt_enabled=True))
    assert dated(dates[0]) == (2030, 1, 12, "2030-01")
    assert dated(dates[6]) == (2030, 7, 17, "2030-07")
    assert dated(dates[11]) == (2031, 0, 17, "2030-12")

  def test_fyllnadsinbetalning_12th_of_2nd_month_over_30k_3rd_of_5th_month_for_the_rest(self) -> None:
    """SFL 62:8, 65 kap."""
    config = get_config("fyllnadsinbetalning")
    # Calendar year 2030: 12 Feb 2031 and 3 May 2031.
    dates = config.generate_dates(2031, make_settings(fyllnadsinbetalning_enabled=True))
    assert [dated(d) for d in dates] == [(2031, 1, 12, "2030-over30k"), (2031, 4, 3, "2030-rest")]
    # Broken year ending June 2030 (starts July): 12 Aug 2030 and 3 Nov 2030.
    broken = config.generate_dates(2030, make_settings(fyllnadsinbetalning_enabled=True, fiscal_year_start_month=7))
    assert [ymd(d) for d in broken] == [(2030, 7, 12), (2030, 10, 3)]


class TestInkomstdeklarationAb:
  """Digital filing deadlines."""

  config = get_config("inkomstdeklaration_ab")

  @pytest.mark.parametrize(
    ("start_month", "year", "due"),
    [
      pytest.param(1, 2025, (2025, 7, 1), id="ends Dec, 1 Aug next year"),
      pytest.param(10, 2025, (2025, 7, 1), id="ends Sep, 1 Aug next year"),
      pytest.param(11, 2025, (2025, 7, 1), id="ends Oct, 1 Aug next year"),
      pytest.param(2, 2025, (2025, 11, 1), id="ends Jan, 1 Dec same year"),
      pytest.param(5, 2025, (2025, 11, 1), id="ends Apr, 1 Dec same year"),
      pytest.param(6, 2026, (2026, 0, 15), id="ends May, 15 Jan next year"),
      pytest.param(7, 2026, (2026, 0, 15), id="ends Jun, 15 Jan next year"),
      pytest.param(8, 2026, (2026, 3, 1), id="ends Jul, 1 Apr next year"),
      pytest.param(9, 2026, (2026, 3, 1), id="ends Aug, 1 Apr next year"),
    ],
  )
  def test_due_date_by_fiscal_year_end(self, start_month: int, year: int, due: tuple[int, int, int]) -> None:
    assert [ymd(d) for d in self.config.generate_dates(year, make_settings(fiscal_year_start_month=start_month))] == [due]

  def test_period_label_for_a_calendar_year(self) -> None:
    assert self.config.generate_dates(2025, make_settings(fiscal_year_start_month=1))[0].period_label == "2024"

  def test_period_label_for_a_broken_fiscal_year(self) -> None:
    assert self.config.generate_dates(2025, make_settings(fiscal_year_start_month=5))[0].period_label == "2024/2025"


class TestArsstamma:
  """6 months after the year end (ABL 7:10)."""

  config = get_config("arsstamma")

  def test_applies_only_to_aktiebolag(self) -> None:
    assert self.config.condition(make_settings()) is True
    assert self.config.condition(make_settings(entity_type="enskild_firma")) is False

  @pytest.mark.parametrize(
    ("start_month", "year", "due"),
    [
      pytest.param(1, 2026, (2026, 5, 30, "2025"), id="ends Dec, 30 Jun next year"),
      pytest.param(5, 2026, (2026, 9, 31, "2025/2026"), id="ends Apr, 31 Oct same year, broken label"),
      pytest.param(9, 2027, (2027, 1, 28, "2025/2026"), id="ends Aug, last day of Feb"),
    ],
  )
  def test_due_date_by_fiscal_year_end(self, start_month: int, year: int, due: tuple[int, int, int, str]) -> None:
    assert [dated(d) for d in self.config.generate_dates(year, make_settings(fiscal_year_start_month=start_month))] == [due]

  def test_no_bokslut_deadline_type_exists_anymore(self) -> None:
    assert "bokslut" not in [c.type for c in TAX_DEADLINE_CONFIGS]


class TestArsredovisning:
  """7 months after the year end (ÅRL 8:3)."""

  @pytest.mark.parametrize(
    ("start_month", "due"),
    [
      pytest.param(1, (2025, 6, 31), id="ends Dec, 31 Jul next year"),
      pytest.param(7, (2025, 0, 31), id="ends Jun, 31 Jan next year"),
      pytest.param(5, (2025, 10, 30), id="ends Apr, 30 Nov same year"),
      pytest.param(4, (2025, 9, 31), id="ends Mar, 31 Oct same year"),
      pytest.param(9, (2025, 2, 31), id="ends Aug, 31 Mar next year"),
      pytest.param(8, (2025, 1, 28), id="ends Jul, last day of Feb"),
    ],
  )
  def test_due_date_by_fiscal_year_end(self, start_month: int, due: tuple[int, int, int]) -> None:
    dates = get_config("arsredovisning").generate_dates(2025, make_settings(fiscal_year_start_month=start_month))
    assert [ymd(d) for d in dates] == [due]


def ekf(**overrides: Any) -> CompanySettingsForDeadlines:
  return make_settings(entity_type="ekonomisk_forening", **overrides)


class TestEkonomiskForening:
  """Juridisk person deadlines with the association wording."""

  def test_files_ink2_on_the_same_digital_schedule_as_an_aktiebolag_under_its_own_rule(self) -> None:
    ab, forening = get_config("inkomstdeklaration_ab"), get_config("inkomstdeklaration_ekonomisk_forening")
    assert ab.condition(ekf()) is False
    assert forening.condition(ekf()) is True
    assert forening.condition(make_settings(entity_type="aktiebolag")) is False
    assert forening.condition(make_settings(entity_type="ideell_forening")) is False
    for month in (1, 5, 7, 9):
      dates = forening.generate_dates(2027, ekf(fiscal_year_start_month=month))
      assert dates and dates == ab.generate_dates(2027, make_settings(fiscal_year_start_month=month))
    assert "Inkomstdeklaration 2" in forening.title_template

  def test_sends_arsredovisning_and_revisionsberattelse_to_bolagsverket_seven_months_after_year_end(self) -> None:
    ab, forening = get_config("arsredovisning"), get_config("arsredovisning_ekonomisk_forening")
    assert ab.condition(ekf()) is False
    assert forening.condition(ekf()) is True
    assert dated(forening.generate_dates(2027, ekf())[0]) == (2027, 6, 31, "2026")
    assert forening.generate_dates(2027, ekf(fiscal_year_start_month=7)) == ab.generate_dates(2027, make_settings(fiscal_year_start_month=7))
    assert "revisionsberättelse" in forening.title_template
    assert "ÅRL 8 kap. 3 §" in forening.description

  def test_starts_the_bolagsverket_filing_duty_with_fiscal_years_beginning_1_january_2025(self) -> None:
    ab, forening = get_config("arsredovisning"), get_config("arsredovisning_ekonomisk_forening")
    # Calendar year 2024 (deadline July 2025) predates the general duty.
    assert forening.generate_dates(2025, ekf()) == []
    assert len(ab.generate_dates(2025, make_settings())) == 1
    # Calendar year 2025 (deadline July 2026) is the first one filed.
    assert dated(forening.generate_dates(2026, ekf())[0]) == (2026, 6, 31, "2025")
    # Brutet räkenskapsår 2024-07-01..2025-06-30 (deadline January 2026) started before the cut-off;
    # 2025-07-01..2026-06-30 (January 2027) did not.
    assert forening.generate_dates(2026, ekf(fiscal_year_start_month=7)) == []
    assert len(forening.generate_dates(2027, ekf(fiscal_year_start_month=7))) == 1

  def test_holds_the_ordinarie_foreningsstamma_within_six_months_of_year_end(self) -> None:
    ab, forening = get_config("arsstamma"), get_config("foreningsstamma")
    assert ab.condition(ekf()) is False
    assert forening.condition(ekf()) is True
    assert dated(forening.generate_dates(2027, ekf())[0]) == (2027, 5, 30, "2026")
    assert forening.generate_dates(2027, ekf(fiscal_year_start_month=5)) == ab.generate_dates(2027, make_settings(fiscal_year_start_month=5))
    assert "EFL 6 kap. 9 §" in forening.description

  def test_never_offers_the_enskild_firma_or_ideell_forening_rules(self) -> None:
    assert get_config("inkomstdeklaration_ef").condition(ekf()) is False
    # Helårsmoms follows the juridisk person schedule (SFL 26 kap. 33 §).
    yearly = get_config("moms_yearly")
    filing = {"moms_period": "yearly", "vat_filing_method": "paper"}
    assert yearly.generate_dates(2027, ekf(**filing))[0] == yearly.generate_dates(2027, make_settings(**filing))[0]


class TestGetAgiPaymentDueDate:
  """The tax payment panel and Betala via banken."""

  SMALL = {"vat_registered": True, "vat_taxable_base_over_40m": False}
  LARGE = {"vat_registered": True, "vat_taxable_base_over_40m": True}

  def test_is_the_12th_of_the_following_month_on_a_banking_day(self) -> None:
    assert get_agi_payment_due_date(2026, 9, self.SMALL) == "2026-10-12"

  def test_moves_a_12th_on_a_saturday_to_the_monday(self) -> None:
    # 12 September 2026 is a Saturday.
    assert get_agi_payment_due_date(2026, 8, self.SMALL) == "2026-09-14"

  def test_is_the_17th_in_august_up_to_the_40m_vat_taxable_base_the_12th_above_it(self) -> None:
    assert get_agi_payment_due_date(2026, 7, self.SMALL) == "2026-08-17"
    assert get_agi_payment_due_date(2026, 7, self.LARGE) == "2026-08-12"

  def test_is_the_17th_in_january_for_everyone_moved_off_a_sunday(self) -> None:
    # 17 January 2027 is a Sunday.
    assert get_agi_payment_due_date(2026, 12, self.SMALL) == "2027-01-18"
    assert get_agi_payment_due_date(2026, 12, self.LARGE) == "2027-01-18"

  def test_has_no_answer_for_a_month_that_does_not_exist(self) -> None:
    assert get_agi_payment_due_date(2026, 13, self.SMALL) is None
