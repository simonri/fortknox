"""Port of src/lib/reports/__tests__/periodisk-sammanstallning-csv.test.ts."""

from decimal import Decimal
from typing import Any

import pytest
from api.reports.periodisk_sammanstallning_csv import PsCsvBuildError, build_periodisk_sammanstallning_csv, format_period_code

FILER = {
  "organization_number": "5560000167",
  "contact_name": "Per Persson",
  "contact_phone": "0123-45690",
  "contact_email": "post@filmkopia.se",
}
QUARTER = {"type": "quarterly", "year": 2025, "period": 2, "start": "2025-04-01", "end": "2025-06-30", "label": "Kvartal 2 2025"}


def row(country: str, vat_number: str, services: int = 0, goods: int = 0) -> dict[str, Any]:
  return {"country": country, "vatNumber": vat_number, "services": Decimal(services), "goods": Decimal(goods), "triangulation": Decimal(0)}


def report(*rows: dict[str, Any], **changes: Any) -> dict[str, Any]:
  period = {"type": "monthly", "year": 2025, "period": 5, "start": "2025-05-01", "end": "2025-05-31", "label": "Maj 2025"}
  return {"period": period, "rows": rows, "warnings": [], **changes}


def text_of(*rows: dict[str, Any]) -> str:
  return build_periodisk_sammanstallning_csv(report(*rows), FILER).content.decode("latin-1")


class TestFormatPeriodCode:
  def test_a_month_is_yymm(self) -> None:
    assert [format_period_code("monthly", year, month) for year, month in ((2025, 5), (2020, 1), (2025, 12))] == ["2505", "2001", "2512"]

  def test_a_quarter_is_yy_q_with_a_hyphen(self) -> None:
    assert (format_period_code("quarterly", 2025, 2), format_period_code("quarterly", 2022, 4)) == ("25-2", "22-4")

  @pytest.mark.parametrize("month", [13, 0])
  def test_refuses_an_invalid_month(self, month: int) -> None:
    with pytest.raises(PsCsvBuildError) as refusal:
      format_period_code("monthly", 2025, month)
    assert refusal.value.reason == "INVALID_PERIOD_CODE"

  @pytest.mark.parametrize("quarter", [5, 0])
  def test_refuses_an_invalid_quarter(self, quarter: int) -> None:
    with pytest.raises(PsCsvBuildError):
      format_period_code("quarterly", 2025, quarter)


class TestBuildPeriodiskSammanstallningCsv:
  def test_the_header_the_filer_and_the_rows(self) -> None:
    assert text_of(row("DE", "123456789", services=10_000), row("FI", "01409351", goods=5_000)) == (
      "SKV574008;\r\n5560000167;2505;Per Persson;0123-45690;post@filmkopia.se\r\nDE123456789;10000;;;\r\nFI01409351;;5000;;\r\n"
    )

  def test_an_empty_bucket_is_a_blank_field_not_a_zero(self) -> None:
    text = text_of(row("DE", "123", services=1_000))
    assert "DE123;1000;;;" in text
    assert ";0;" not in text

  def test_a_negative_amount_is_a_signed_integer(self) -> None:
    assert "DE123;-1234;;;" in text_of(row("DE", "123", services=-1_234))

  def test_swedish_letters_are_one_latin1_byte_each(self) -> None:
    content = build_periodisk_sammanstallning_csv(report(), {**FILER, "contact_name": "Åsa Östberg"}).content
    assert b";\xc5sa \xd6stberg;" in content

  def test_refuses_while_a_warning_blocks(self) -> None:
    blocked = report(warnings=[{"level": "error", "code": "MISSING_COUNTRY", "message": "oops"}])
    with pytest.raises(PsCsvBuildError) as refusal:
      build_periodisk_sammanstallning_csv(blocked, FILER)
    assert refusal.value.reason == "BLOCKING_WARNINGS"

  def test_refuses_without_the_filers_contact(self) -> None:
    with pytest.raises(PsCsvBuildError) as refusal:
      build_periodisk_sammanstallning_csv(report(), {**FILER, "contact_email": ""})
    assert refusal.value.reason == "MISSING_FILER_INFO"

  def test_leaves_out_a_row_with_nothing_in_any_bucket(self) -> None:
    text = text_of(row("DE", "111", services=100), row("FR", "222"))
    assert "DE111" in text
    assert "FR222" not in text

  def test_the_filename_of_a_month(self) -> None:
    assert build_periodisk_sammanstallning_csv(report(), FILER).filename == "Periodisk_sammanstallning_5560000167_2505.csv"

  def test_the_filename_of_a_quarter(self) -> None:
    assert build_periodisk_sammanstallning_csv(report(period=QUARTER), FILER).filename == "Periodisk_sammanstallning_5560000167_25Q2.csv"

  def test_strips_the_organisation_number_to_its_digits(self) -> None:
    built = build_periodisk_sammanstallning_csv(report(), {**FILER, "organization_number": "556000-0167"})
    assert "5560000167" in built.filename
    assert b"5560000167;" in built.content
