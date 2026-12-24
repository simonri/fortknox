"""Port of src/lib/salary/__tests__/effective-figures.test.ts (14 cases)."""

from dataclasses import asdict
from typing import Any

from api.money import round_ore_double
from api.salary.declared_avgifter import declared_avgifter_for_run
from api.salary.effective_figures import DeclaredAvgifterNote, declared_avgifter_note, effective_row, effective_run_totals
from api.salary.effective_figures_schema import EffectiveFiguresSchema
from api.salary.salary_entries import salary_run_data_from_rows

F_SKATT = {"f_skatt_status": "f_skatt"}
NO_VACATION = {"vacation_accrual": 0, "vacation_accrual_avgifter": 0}


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "gross_salary": 30000,
    "tax_withheld": 7000,
    "tax_withheld_override": None,
    "net_salary": 23000,
    "avgifter_amount": 9426,
    "avgifter_amount_override": None,
    "vacation_accrual": 3600,
    "vacation_accrual_avgifter": 1131.12,
    "employee": {"f_skatt_status": "a_skatt"},
    **overrides,
  }


class TestEffectiveRow:
  def test_returns_the_calculated_figures_when_nothing_is_overridden(self) -> None:
    figures = asdict(effective_row(row()))
    assert figures == {
      "gross_salary": 30000,
      "tax_withheld": 7000,
      "extra_tax_withheld": 0,
      "net_salary": 23000,
      "avgifter_amount": 9426,
      "vacation_accrual": 3600,
      "employer_cost": 44157.12,
      "tax_overridden": False,
      "avgifter_overridden": False,
    }
    # The schema the surfaces answer it with (effective-figures-schema.ts) holds the same keys.
    assert EffectiveFiguresSchema.model_validate(figures).model_dump() == figures

  def test_applies_a_tax_override_and_moves_the_net_by_the_same_amount(self) -> None:
    eff = effective_row(row(tax_withheld_override=9000))
    # Tax does not change the employer cost.
    assert (eff.tax_withheld, eff.net_salary, eff.tax_overridden, eff.employer_cost) == (9000, 21000, True, 44157.12)

  def test_passes_the_frozen_forhojt_skatteavdrag_through_and_drops_it_under_a_tax_override(self) -> None:
    assert effective_row(row(tax_withheld=10000, extra_tax_withheld=3000)).extra_tax_withheld == 3000
    overridden = effective_row(row(tax_withheld=10000, extra_tax_withheld=3000, tax_withheld_override=9000))
    assert (overridden.tax_withheld, overridden.extra_tax_withheld) == (9000, 0)

  def test_applies_a_zero_tax_override(self) -> None:
    eff = effective_row(row(tax_withheld_override=0))
    assert (eff.tax_withheld, eff.net_salary) == (0, 30000)

  def test_applies_an_avgifter_override_to_avgifter_and_employer_cost(self) -> None:
    eff = effective_row(row(avgifter_amount_override=0))
    assert (eff.avgifter_amount, eff.avgifter_overridden, eff.employer_cost) == (0, True, 34731.12)

  def test_ignores_an_avgifter_override_on_an_f_skatt_row_as_the_agi_and_the_booking_do(self) -> None:
    eff = effective_row(row(avgifter_amount=0, avgifter_amount_override=5000, **NO_VACATION, employee=F_SKATT))
    assert (eff.avgifter_amount, eff.avgifter_overridden, eff.employer_cost) == (0, False, 30000)


class TestEffectiveRunTotals:
  def test_sums_the_effective_figures_an_f_skatt_row_ignores_its_avgifter_override(self) -> None:
    f_skatt = row(tax_withheld=0, net_salary=30000, avgifter_amount=0, avgifter_amount_override=5000, **NO_VACATION, employee=F_SKATT)
    assert asdict(effective_run_totals([row(tax_withheld_override=8000, avgifter_amount_override=9000), f_skatt])) == {
      "total_gross": 60000,
      "total_tax": 8000,
      "total_net": 52000,
      "total_avgifter": 9000,
      "total_vacation_accrual": 3600,
      "total_employer_cost": 73731.12,
    }

  def test_rounds_each_step_to_whole_ore(self) -> None:
    totals = effective_run_totals([row(gross_salary=0.1, tax_withheld=0, net_salary=0.1, avgifter_amount=0.03, **NO_VACATION)] * 10)
    assert (totals.total_gross, totals.total_net, totals.total_avgifter, totals.total_employer_cost) == (1, 1, 0.3, 1.3)

  def test_is_all_zeros_for_an_empty_roster(self) -> None:
    assert effective_run_totals([]).total_net == 0


class TestParityWithTheBookingInput:
  """The booking maps the stored rows through salary_run_data_from_rows; every surface that SHOWS a figure reads it through
  effective_row. The two must agree for every override shape, or a preview shows one number and the verifikat another."""

  ROWS = [
    {**row(), "employee_id": "e-plain", "avgifter_rate": 0.3142, "avgifter_basis": 30000},
    {**row(tax_withheld_override=9000, avgifter_amount_override=8000), "employee_id": "e-both", "avgifter_rate": 0.3142, "avgifter_basis": 30000},
    {**row(tax_withheld_override=0), "employee_id": "e-tax-zero", "avgifter_rate": 0.3142, "avgifter_basis": 30000},
    {**row(avgifter_amount_override=0), "employee_id": "e-avg-zero", "avgifter_rate": 0.3142, "avgifter_basis": 30000},
    {
      **row(gross_salary=15000, tax_withheld=0, net_salary=15000, avgifter_amount=0, avgifter_amount_override=5000, **NO_VACATION, employee=F_SKATT),
      "employee_id": "e-fskatt",
      "avgifter_rate": 0,
      "avgifter_basis": 0,
    },
    {
      **row(gross_salary=12345.67, tax_withheld=2345, net_salary=10000.67, tax_withheld_override=3000.5),
      "employee_id": "e-ore",
      "avgifter_rate": 0.3142,
      "avgifter_basis": 12345.67,
    },
  ]

  def test_agrees_on_tax_net_avgifter_and_employer_cost_for_every_row(self) -> None:
    run = {"id": "run-1", "period_year": 2026, "period_month": 9, "payment_date": "2026-09-25", "voucher_series": "L", "total_gross": 0}
    booking = salary_run_data_from_rows(run, [{**r, "line_items": []} for r in self.ROWS])
    for sre, booked in zip(self.ROWS, booking["employees"], strict=True):
      eff = effective_row(sre)
      cost = booked["gross_salary"] + booked["avgifter_amount"] + booked["vacation_accrual"] + booked["vacation_accrual_avgifter"]
      assert (sre["employee_id"], eff.tax_withheld, eff.net_salary, eff.avgifter_amount, eff.employer_cost, eff.avgifter_overridden) == (
        booked["employee_id"],
        booked["tax_withheld"],
        round_ore_double(booked["net_salary"]),
        booked["avgifter_amount"],
        round_ore_double(cost),
        booked["avgifter_amount_overridden"],
      )


class TestDeclaredAvgifterNote:
  def run_row(self, **overrides: Any) -> dict[str, Any]:
    figures = {"gross_salary": 3456.78, "avgifter_amount": 1086.12, "avgifter_basis": 3456.78, "avgifter_rate": 0.3142, "avgifter_category": "standard"}
    return row(**{**figures, **overrides})

  def test_pairs_the_ore_exact_avgift_with_the_declared_one_on_whole_krona_underlag(self) -> None:
    note = declared_avgifter_note([self.run_row()], {"avgifterTotal": 0.3142})
    assert note == DeclaredAvgifterNote(computed=1086.12, declared=1085, declared_underlag=3456)

  def test_takes_the_declared_side_from_the_function_the_agi_files_with(self) -> None:
    rows = [self.run_row(), self.run_row(avgifter_basis=30000.99, avgifter_amount=9426.51), self.run_row(avgifter_amount_override=500.75)]
    note = declared_avgifter_note(rows, {"avgifterTotal": 0.3142})
    assert note is not None
    assert note.declared == declared_avgifter_for_run(rows, {"avgifterTotal": 0.3142}).total_amount
    assert note.computed == effective_run_totals(rows).total_avgifter

  def test_is_none_when_the_computed_avgift_already_is_the_declared_whole_krona_amount(self) -> None:
    # 40 000 x 31,42 % = 12 568,00 exactly: nothing to explain.
    assert declared_avgifter_note([self.run_row(avgifter_basis=40000, avgifter_amount=12568)], None) is None

  def test_is_none_for_a_run_without_avgifter(self) -> None:
    assert declared_avgifter_note([self.run_row(avgifter_basis=0, avgifter_amount=0, employee=F_SKATT)], None) is None
