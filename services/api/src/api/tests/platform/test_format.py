"""Accounted's src/lib/__tests__/format.test.ts and utils.test.ts against api.common.format / api.common.utils
(same scenarios, same expected values). The process zone is UTC, as in Accounted's test runs."""

import asyncio
import re
from datetime import UTC, datetime

import pytest
from api.common.format import format_amount, format_currency, format_date, format_date_time, format_whole_kr, intl_decimal, swedish_today
from api.common.utils import is_sane_date_string, with_timeout


def norm(s: str) -> str:
  """Intl's sv-SE group separator (U+00A0 or U+202F by ICU version) and U+2212 minus, as plain ASCII."""
  return re.sub(r"\s", " ", s).replace("−", "-")


# ── format.test.ts ──────────────────────────────────────────────────────────────────────────────────────────


class TestFormatAmount:
  def test_renders_two_decimals_with_sv_se_grouping_and_no_currency_symbol(self) -> None:
    assert norm(format_amount(1234.5)) == "1 234,50"
    assert norm(format_amount(0)) == "0,00"
    assert norm(format_amount(-1234.56)) == "-1 234,56"

  def test_does_not_include_kr_or_the_sek_symbol(self) -> None:
    assert not re.search(r"kr|SEK", format_amount(100))


class TestFormatWholeKr:
  def test_rounds_to_whole_krona_with_grouping_no_decimals(self) -> None:
    assert norm(format_whole_kr(1234.56)) == "1 235"
    assert norm(format_whole_kr(999.4)) == "999"
    assert norm(format_whole_kr(0)) == "0"


class TestFormatDateTime:
  def test_renders_iso_ordered_date_and_time(self) -> None:
    assert format_date_time("2026-05-11T14:30:00") == "2026-05-11 14:30"

  def test_accepts_a_date_instance(self) -> None:
    # new Date('2026-01-02T09:05:00') is local (UTC) wall-clock time: a naive datetime.
    assert format_date_time(datetime(2026, 1, 2, 9, 5)) == "2026-01-02 09:05"

  def test_stays_date_aligned_with_format_date_on_the_date_portion(self) -> None:
    iso = "2026-12-31T23:59:00"
    assert format_date_time(iso).startswith(format_date(iso))


class TestFormatDate:
  def test_formats_a_valid_iso_date(self) -> None:
    assert format_date("2026-05-11") == "2026-05-11"

  def test_fails_closed_on_a_malformed_date_instead_of_throwing(self) -> None:
    # A 6-digit year ('202403-02-05', the real incident) is an Invalid Date; it must degrade, not raise.
    assert format_date("202403-02-05") == "-"
    assert format_date("not-a-date") == "-"


class TestIsSaneDateString:
  def test_accepts_real_in_range_yyyy_mm_dd_dates(self) -> None:
    assert is_sane_date_string("2026-06-04") is True
    assert is_sane_date_string("2024-03-02") is True

  def test_rejects_the_6_digit_year_corruption_from_native_date_inputs(self) -> None:
    assert is_sane_date_string("202403-02-05") is False

  def test_rejects_impossible_and_out_of_range_dates(self) -> None:
    assert is_sane_date_string("2024-13-40") is False
    assert is_sane_date_string("1899-12-31") is False
    assert is_sane_date_string("2101-01-01") is False

  def test_rejects_empty_and_non_date_strings(self) -> None:
    assert is_sane_date_string("") is False
    assert is_sane_date_string("not-a-date") is False


# ── utils.test.ts ───────────────────────────────────────────────────────────────────────────────────────────


class TestSwedishToday:
  def test_formats_the_date_as_iso_with_a_swedish_weekday(self) -> None:
    assert swedish_today(datetime(2026, 1, 1, 12, 0, tzinfo=UTC)) == "2026-01-01 (torsdag)"

  def test_reports_the_date_in_europe_stockholm_not_utc(self) -> None:
    assert swedish_today(datetime(2026, 5, 26, 23, 30, tzinfo=UTC)) == "2026-05-27 (onsdag)"

  def test_omits_clock_time_so_the_cached_prompt_prefix_stays_stable_across_a_day(self) -> None:
    morning = swedish_today(datetime(2026, 5, 27, 6, 0, tzinfo=UTC))
    evening = swedish_today(datetime(2026, 5, 27, 18, 0, tzinfo=UTC))
    assert morning == evening
    assert not re.search(r"\d{2}:\d{2}", morning)


class TestFormatCurrency:
  def test_falls_back_to_sek_for_a_null_currency_instead_of_throwing(self) -> None:
    assert format_currency(1234.5, None) == format_currency(1234.5, "SEK")

  def test_falls_back_to_sek_for_undefined_and_for_an_empty_string(self) -> None:
    assert format_currency(10) == format_currency(10, "SEK")
    assert format_currency(10, "") == format_currency(10, "SEK")

  def test_still_honours_a_real_currency_code(self) -> None:
    assert "€" in format_currency(10, "EUR")

  def test_degrades_to_the_number_plus_the_raw_value_for_an_invalid_code_instead_of_throwing(self) -> None:
    # new Intl.NumberFormat('sv-SE').format(1250) and with minimumFractionDigits 2 (maximum then defaults to 3).
    assert format_currency(1250, "&#107;&#114;") == f"{intl_decimal(1250)} &#107;&#114;"
    assert format_currency(10.5, "KR", minimum_fraction_digits=2) == f"{intl_decimal(10.5, minimum_fraction_digits=2, maximum_fraction_digits=3)} KR"


class TestWithTimeout:
  @pytest.mark.asyncio
  async def test_resolves_with_the_promise_value_when_it_settles_in_time(self) -> None:
    async def ok() -> str:
      return "ok"

    assert await with_timeout(ok(), 1000) == "ok"

  @pytest.mark.asyncio
  async def test_rejects_when_the_promise_exceeds_the_deadline(self) -> None:
    async def slow() -> str:
      await asyncio.sleep(0.2)
      return "late"

    with pytest.raises(Exception, match="Timeout after 50ms"):
      await with_timeout(slow(), 50)

  @pytest.mark.asyncio
  async def test_rejects_when_the_promise_itself_rejects(self) -> None:
    async def failing() -> str:
      raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
      await with_timeout(failing(), 1000)
