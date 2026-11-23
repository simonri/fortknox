"""Port of src/lib/salary/__tests__/vacation-year.test.ts (7 cases): the current vacation year per basis and how the
semesterår control renders."""

from api.salary.vacation_year import get_current_vacation_year, vacation_basis_control


class TestGetCurrentVacationYear:
  def test_calendar_basis_spans_jan_1_to_dec_31_of_the_same_year(self) -> None:
    assert get_current_vacation_year("2026-09-28", "calendar") == {"start": "2026-01-01", "end": "2026-12-31"}
    assert get_current_vacation_year("2026-01-01", "calendar") == {"start": "2026-01-01", "end": "2026-12-31"}
    assert get_current_vacation_year("2026-12-31", "calendar") == {"start": "2026-01-01", "end": "2026-12-31"}

  def test_statutory_basis_spans_apr_1_to_mar_31_of_the_next_year(self) -> None:
    assert get_current_vacation_year("2026-09-28", "statutory_apr_mar") == {"start": "2026-04-01", "end": "2027-03-31"}
    assert get_current_vacation_year("2026-04-01", "statutory_apr_mar") == {"start": "2026-04-01", "end": "2027-03-31"}

  def test_statutory_basis_puts_jan_to_mar_in_the_year_that_started_the_previous_april(self) -> None:
    assert get_current_vacation_year("2027-03-31", "statutory_apr_mar") == {"start": "2026-04-01", "end": "2027-03-31"}
    assert get_current_vacation_year("2027-01-15", "statutory_apr_mar") == {"start": "2026-04-01", "end": "2027-03-31"}


class TestVacationBasisControl:
  def test_offers_the_choice_only_when_the_settings_service_accepts_a_change(self) -> None:
    assert vacation_basis_control({"changeable": True, "reason": None}, False) == {"state": "choice"}

  def test_locks_with_the_open_balances_reason_the_service_gave(self) -> None:
    assert vacation_basis_control({"changeable": False, "reason": "SETTINGS_VACATION_BASIS_OPEN_BALANCES"}, False) == {
      "state": "locked",
      "reason": "open_balances",
    }

  def test_fails_closed_a_failed_check_or_an_unknown_refusal_locks_the_choice(self) -> None:
    assert vacation_basis_control(None, True) == {"state": "locked", "reason": "check_failed"}
    assert vacation_basis_control({"changeable": True, "reason": None}, True) == {"state": "locked", "reason": "check_failed"}
    assert vacation_basis_control({"changeable": False, "reason": "SOMETHING_NEW"}, False) == {"state": "locked", "reason": "check_failed"}

  def test_is_neither_a_choice_nor_locked_while_the_check_is_in_flight(self) -> None:
    assert vacation_basis_control(None, False) == {"state": "checking"}
