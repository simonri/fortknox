"""Port of src/lib/salary/__tests__/medelantal.test.ts (16 cases): the FTE-weighted medelantal anställda and the
override resolver the årsredovisning note and the iXBRL fact share."""

from decimal import Decimal

from api.salary.medelantal import compute_medelantal_anstallda, has_medelantal_override, resolve_medelantal_anstallda


def _emp(start: str, end: str | None = None, degree: float | int | Decimal = 100) -> dict[str, object]:
  return {"employment_start": start, "employment_end": end, "employment_degree": degree}


class TestResolveMedelantalAnstallda:
  START = "2025-07-01"
  END = "2026-06-30"
  # The support case: owner registered in Löner from 2026-01-01 in a July-June year. 181 / 365 = 0.496 rounds to 0
  # although salary was drawn all year.
  HALF_YEAR_OWNER = [_emp("2026-01-01")]
  FULL_YEAR = [_emp("2020-01-01")]

  def test_falls_back_to_the_fte_average_when_no_override_is_set(self) -> None:
    assert resolve_medelantal_anstallda(None, self.HALF_YEAR_OWNER, self.START, self.END) == 0

  def test_lets_a_manual_figure_replace_the_fte_average(self) -> None:
    assert resolve_medelantal_anstallda(1, self.HALF_YEAR_OWNER, self.START, self.END) == 1
    assert resolve_medelantal_anstallda(3, [], self.START, self.END) == 3

  def test_treats_an_explicit_0_as_an_override_not_as_unset(self) -> None:
    assert resolve_medelantal_anstallda(0, self.FULL_YEAR, self.START, self.END) == 0

  def test_ignores_a_negative_or_non_finite_override(self) -> None:
    assert resolve_medelantal_anstallda(-1, self.FULL_YEAR, self.START, self.END) == 1
    assert resolve_medelantal_anstallda(float("nan"), self.FULL_YEAR, self.START, self.END) == 1

  def test_override_predicate_takes_numbers_only(self) -> None:
    # The TS's `typeof override === 'number'`: a bool or a numeric string is no override.
    assert has_medelantal_override(Decimal(2)) is True
    assert has_medelantal_override(True) is False
    assert has_medelantal_override("2") is False
    assert has_medelantal_override(float("inf")) is False


class TestComputeMedelantalAnstallda:
  START = "2025-01-01"
  END = "2025-12-31"

  def test_returns_0_for_empty_list(self) -> None:
    assert compute_medelantal_anstallda([], self.START, self.END) == 0

  def test_counts_a_full_year_full_time_employee_as_1(self) -> None:
    assert compute_medelantal_anstallda([_emp("2024-01-01")], self.START, self.END) == 1

  def test_counts_a_half_year_hire_as_0_5_rounding_to_1(self) -> None:
    # 184 / 365 = 0.504 -> 1
    assert compute_medelantal_anstallda([_emp("2025-07-01")], self.START, self.END) == 1

  def test_counts_a_50_percent_full_year_employee_as_0_5_rounding_to_1(self) -> None:
    # 365 * 0.5 / 365 = 0.5 -> JS Math.round(0.5) = 1 (Python's round would give 0).
    assert compute_medelantal_anstallda([_emp("2024-01-01", degree=50)], self.START, self.END) == 1

  def test_counts_a_terminated_employee_correctly(self) -> None:
    # Mar 1 - Aug 31 = 184 days, 100 % -> 184/365 = 0.504 -> 1
    assert compute_medelantal_anstallda([_emp("2025-03-01", "2025-08-31")], self.START, self.END) == 1

  def test_weights_by_employment_degree_on_a_partial_year(self) -> None:
    # Mar 1 - Aug 31 (184 days) at 80 % -> 147.2/365 = 0.403 -> 0
    assert compute_medelantal_anstallda([_emp("2025-03-01", "2025-08-31", 80)], self.START, self.END) == 0

  def test_sums_across_multiple_employees(self) -> None:
    # Two full-time employees all year + one half-year hire = 2.5 -> 3
    assert compute_medelantal_anstallda([_emp("2024-01-01"), _emp("2024-01-01"), _emp("2025-07-01")], self.START, self.END) == 3

  def test_clamps_employment_degree_to_0_100(self) -> None:
    assert compute_medelantal_anstallda([_emp("2024-01-01", degree=200)], self.START, self.END) == 1

  def test_takes_the_numeric_degree_postgres_answers(self) -> None:
    assert compute_medelantal_anstallda([_emp("2024-01-01", degree=Decimal("50.00"))], self.START, self.END) == 1

  def test_ignores_employees_terminated_before_period_start(self) -> None:
    assert compute_medelantal_anstallda([_emp("2024-01-01", "2024-12-31")], self.START, self.END) == 0

  def test_ignores_employees_hired_after_period_end(self) -> None:
    assert compute_medelantal_anstallda([_emp("2026-01-01")], self.START, self.END) == 0

  def test_handles_a_brutet_rakenskapsar(self) -> None:
    assert compute_medelantal_anstallda([_emp("2024-01-01")], "2025-07-01", "2026-06-30") == 1

  def test_returns_0_for_period_with_zero_length(self) -> None:
    assert compute_medelantal_anstallda([_emp("2024-01-01")], "2025-01-01", "2024-12-31") == 0
