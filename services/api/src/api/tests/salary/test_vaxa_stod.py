"""Port of src/lib/salary/__tests__/vaxa-stod.test.ts (11 cases): which payments are växa-stöd refund months (from
2026, never past the 24th calendar month), the window's last day, and the refund warning's text."""

from typing import Any

from api.salary.vaxa_stod import VAXA_STOD_REFUND_FROM, is_vaxa_stod_refund_month, vaxa_stod_last_day, vaxa_stod_refund_warning

WIN: dict[str, Any] = {"eligible": True, "start": "2025-06-01", "end": "2027-05-31"}


class TestIsVaxaStodRefundMonth:
  def test_is_a_refund_month_inside_the_window_from_2026_01_01(self) -> None:
    assert is_vaxa_stod_refund_month(WIN, VAXA_STOD_REFUND_FROM) is True
    assert is_vaxa_stod_refund_month(WIN, "2026-09-25") is True
    assert is_vaxa_stod_refund_month(WIN, "2027-05-31") is True

  def test_is_never_one_before_2026_that_pay_fell_under_the_old_reduced_sats_law(self) -> None:
    assert is_vaxa_stod_refund_month(WIN, "2025-12-25") is False

  def test_respects_the_window_and_the_eligibility_flag(self) -> None:
    assert is_vaxa_stod_refund_month(WIN, "2027-06-25") is False
    assert is_vaxa_stod_refund_month({**WIN, "start": "2026-10-01"}, "2026-09-25") is False
    assert is_vaxa_stod_refund_month({**WIN, "eligible": False}, "2026-09-25") is False
    assert is_vaxa_stod_refund_month({**WIN, "start": None}, "2026-09-25") is False

  def test_runs_a_window_without_an_end_date_until_the_24th_calendar_month_not_forever(self) -> None:
    open_window = {"eligible": True, "start": "2026-01-15", "end": None}
    # Month 1 is 2026-01, month 24 is 2027-12.
    assert is_vaxa_stod_refund_month(open_window, "2026-09-25") is True
    assert is_vaxa_stod_refund_month(open_window, "2027-12-31") is True
    assert is_vaxa_stod_refund_month(open_window, "2028-01-25") is False
    assert is_vaxa_stod_refund_month({**WIN, "end": None}, "2027-05-25") is True
    assert is_vaxa_stod_refund_month({**WIN, "end": None}, "2027-06-25") is False

  def test_never_runs_past_24_months_even_when_the_stored_end_date_is_later(self) -> None:
    assert is_vaxa_stod_refund_month({**WIN, "end": "2028-12-31"}, "2027-05-31") is True
    assert is_vaxa_stod_refund_month({**WIN, "end": "2028-12-31"}, "2027-06-25") is False

  def test_is_never_one_for_a_start_date_it_cannot_read(self) -> None:
    assert is_vaxa_stod_refund_month({**WIN, "start": "juni 2025"}, "2026-09-25") is False


class TestVaxaStodLastDay:
  def test_is_the_last_day_of_the_24th_calendar_month_counted_from_the_start_month(self) -> None:
    assert vaxa_stod_last_day("2025-06-01") == "2027-05-31"
    assert vaxa_stod_last_day("2026-01-15") == "2027-12-31"
    assert vaxa_stod_last_day("2026-03-31") == "2028-02-29"
    assert vaxa_stod_last_day("2025-12-01") == "2027-11-30"

  def test_is_none_for_a_date_that_is_not_yyyy_mm_dd(self) -> None:
    assert vaxa_stod_last_day("") is None
    assert vaxa_stod_last_day("2025/06/01") is None


class TestVaxaStodRefundWarning:
  def test_is_none_when_no_employee_has_a_vaxa_stod_month(self) -> None:
    assert vaxa_stod_refund_warning([]) is None

  def test_names_every_employee_and_says_the_refund_has_to_be_applied_for(self) -> None:
    warning = vaxa_stod_refund_warning(["Anna Andersson", "Bo Berg"])
    assert warning is not None
    assert "Anna Andersson, Bo Berg" in warning
    assert "redovisas utan växa-stöd" in warning
    assert "Ansök om återbetalning hos Skatteverket" in warning
    assert "senast ett år efter kalendermånaden" in warning

  def test_says_the_cap_is_per_calendar_month_since_each_payment_is_capped_on_its_own(self) -> None:
    assert "Taket gäller per kalendermånad" in (vaxa_stod_refund_warning(["Anna Andersson"]) or "")
