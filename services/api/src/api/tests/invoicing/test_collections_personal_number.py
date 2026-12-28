"""Ports of src/lib/collections/__tests__/{personal-number,provider-mark}.test.ts."""

from datetime import UTC, datetime
from typing import Any

import pytest
from api.invoices.collections_personal_number import (
  ADULT_AGE,
  PERSONAL_NUMBER_PLACEHOLDER,
  DebtorPersonalNumber,
  normalize_debtor_personal_number,
  strip_personal_numbers,
  strip_personal_numbers_deep,
)
from api.invoices.collections_provider_mark import provider_mark_url

NOW = datetime(2026, 10, 6, 10, tzinfo=UTC)


def normalize(value: str | None) -> DebtorPersonalNumber:
  return normalize_debtor_personal_number(value, NOW, "2026-10-06")


def valid(digits: str, age: int) -> dict[str, Any]:
  return {"status": "valid", "digits": digits, "age": age}


class TestNormalizeDebtorPersonalNumber:
  @pytest.mark.parametrize("written", ["19800101-1231", "198001011231"])
  def test_keeps_a_twelve_digit_number_and_ages_it(self, written: str) -> None:
    assert normalize(written) == valid("198001011231", 46)

  def test_gives_a_ten_digit_number_with_a_hyphen_the_century_that_makes_the_person_at_most_99(self) -> None:
    assert normalize("800101-1231") == valid("198001011231", 46)
    assert normalize("0701011231") == valid("200701011231", 19)

  def test_gives_a_ten_digit_number_with_a_plus_the_century_before(self) -> None:
    assert normalize("121212+1212") == valid("191212121212", 113)

  def test_accepts_a_samordningsnummer_and_ages_it_from_its_real_day(self) -> None:
    assert normalize("800161-1238") == valid("198001611238", 46)

  @pytest.mark.parametrize("written", ["800101-1232", "800230-1235", "80-01-01-1231", "5560125790x"])
  def test_refuses_a_wrong_check_digit_a_date_that_does_not_exist_and_other_shapes(self, written: str) -> None:
    assert normalize(written) == {"status": "invalid"}

  @pytest.mark.parametrize("written", [None, "  "])
  def test_answers_none_for_nothing_stored(self, written: str | None) -> None:
    assert normalize(written) == {"status": "none"}

  def test_ages_on_the_birthday_18_on_the_day_17_the_day_before(self) -> None:
    assert normalize("20081006-1234") == valid("200810061234", ADULT_AGE)
    assert normalize("20081007-1233") == valid("200810071233", ADULT_AGE - 1)
    assert normalize("121212-1212") == valid("201212121212", 13)


class TestStripPersonalNumbers:
  @pytest.mark.parametrize("written", ["19800101-1231", "800101-1231", "198001011231", "8001011231", "800101 1231"])
  def test_replaces_anything_shaped_like_a_personnummer_in_any_written_form(self, written: str) -> None:
    assert strip_personal_numbers(f"Gäldenär {written} meddelad") == f"Gäldenär {PERSONAL_NUMBER_PLACEHOLDER} meddelad"

  @pytest.mark.parametrize("text", ["Org 556012-5790, belopp 1250", "OCR 1234567890123"])
  def test_leaves_org_numbers_amounts_and_longer_digit_runs_alone(self, text: str) -> None:
    assert strip_personal_numbers(text) == text

  def test_walks_every_string_of_a_json_value(self) -> None:
    value = {"label": "Kund 800101-1231", "nested": [{"note": "198001011231"}, 5, None], "ok": True}
    assert strip_personal_numbers_deep(value) == {
      "label": f"Kund {PERSONAL_NUMBER_PLACEHOLDER}",
      "nested": [{"note": PERSONAL_NUMBER_PLACEHOLDER}, 5, None],
      "ok": True,
    }

  def test_strips_a_personnummer_sent_as_a_json_number_and_leaves_amounts_and_org_numbers_as_numbers(self) -> None:
    value = {"ssn": 198001011231, "short": 8001011231, "amount": 1250, "org": 5560125790, "rate": 12.5}
    assert strip_personal_numbers_deep(value) == {**value, "ssn": PERSONAL_NUMBER_PLACEHOLDER, "short": PERSONAL_NUMBER_PLACEHOLDER}


class TestProviderMarkUrl:
  @pytest.mark.parametrize(
    ("base", "ref", "url"),
    [
      ("https://connect.example.test", "acme-inkasso", "https://connect.example.test/providers/acme-inkasso.svg"),
      ("https://connect.example.test/base/", "acme", "https://connect.example.test/base/providers/acme.svg"),
    ],
  )
  def test_puts_the_mark_beside_the_catalogue_on_the_connector_origin(self, base: str, ref: str, url: str) -> None:
    assert provider_mark_url(base, ref) == url

  def test_encodes_the_ref_which_is_opaque(self) -> None:
    assert provider_mark_url("https://connect.example.test", "a b/c") == "https://connect.example.test/providers/a%20b%2Fc.svg"

  def test_allows_plain_http_only_for_a_loopback_dev_server(self) -> None:
    for host in ("127.0.0.1", "localhost"):
      assert provider_mark_url(f"http://{host}:3420", "acme") == f"http://{host}:3420/providers/acme.svg"
    assert provider_mark_url("http://connect.example.test", "acme") is None

  @pytest.mark.parametrize(
    ("base", "ref"), [(None, "acme"), ("https://connect.example.test", None), ("https://connect.example.test", "  "), ("not a url", "acme")]
  )
  def test_has_none_without_a_base_a_ref_or_a_valid_url(self, base: str | None, ref: str | None) -> None:
    assert provider_mark_url(base, ref) is None
