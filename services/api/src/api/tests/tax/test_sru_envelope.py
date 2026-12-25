"""Port of src/lib/reports/sru/__tests__/envelope.test.ts (14 cases: the it.each as 8 parametrizations, and 6)."""

import re
from datetime import UTC, datetime

import pytest
from api.tax.sru.envelope import build_info_sru, sru_blankett_type, sru_file, sru_period_suffix, sru_text

NOW = datetime(2026, 3, 1, 8, 5, 7, tzinfo=UTC)  # 09:05:07 in Sweden


class TestSruPeriodSuffix:
  """swedish-sru-filing file-format.md §2."""

  @pytest.mark.parametrize(
    ("end", "suffix"),
    [
      *(("2025-01-31", "P1"), ("2025-04-30", "P1")),
      *(("2025-05-31", "P2"), ("2025-06-30", "P2")),
      # Both generators answered P2 for July and August: Skatteverket's P3.
      *(("2025-07-31", "P3"), ("2025-08-31", "P3")),
      *(("2025-09-30", "P4"), ("2025-12-31", "P4")),
    ],
  )
  def test_a_rakenskapsar_ending(self, end: str, suffix: str) -> None:
    assert sru_period_suffix(end) == suffix

  def test_names_the_income_year_the_rakenskapsar_ends_in(self) -> None:
    assert sru_blankett_type("INK2R", "2025-06-30") == "INK2R-2025P2"
    assert sru_blankett_type("NE", "2024-12-31") == "NE-2024P4"


def test_sru_text_drops_the_reserved_hash_turns_line_breaks_into_spaces_and_caps_at_250() -> None:
  assert sru_text("A#B\r\nC") == "AB  C"
  assert len(sru_text("x" * 300)) == 250


class TestBuildInfoSru:
  def test_writes_the_posts_in_the_prescribed_order_crlf_terminated(self) -> None:
    info = build_info_sru(
      {
        "identity12": "165566778899",
        "name": "Test AB",
        "addressLine1": "Gatan 1",
        "postalCode": "111 22",
        "city": "Stockholm",
        "email": "a@b.se",
      },
      NOW,
    ).split("\r\n")
    assert re.fullmatch(r"#PROGRAM \S+ 1\.0", info.pop(3))
    assert info == [
      "#DATABESKRIVNING_START",
      "#PRODUKT SRU",
      "#SKAPAD 20260301 090507",
      "#FILNAMN BLANKETTER.SRU",
      "#DATABESKRIVNING_SLUT",
      "#MEDIELEV_START",
      "#ORGNR 165566778899",
      "#NAMN Test AB",
      "#ADRESS Gatan 1",
      # #POSTNR is the 5-digit postal code (file-format.md §1); INK2 used to write "111 22" as entered.
      "#POSTNR 11122",
      "#POSTORT Stockholm",
      "#EMAIL a@b.se",
      "#MEDIELEV_SLUT",
      "",
    ]

  def test_falls_back_to_the_placeholders_and_leaves_the_optional_posts_out(self) -> None:
    info = build_info_sru({"identity12": "000000000000", "name": "X", "postalCode": None, "city": None}, NOW)
    assert "#POSTNR 00000\r\n#POSTORT Okänd\r\n" in info
    assert "#ADRESS" not in info
    assert "#EMAIL" not in info

  def test_sanitises_the_e_mail_like_every_other_text_post(self) -> None:
    assert "#EMAIL ab@c.se \r\n" in build_info_sru({"identity12": "1", "name": "X", "email": "a#b@c.se\n"}, NOW)


def test_sru_file_terminates_every_line_with_crlf() -> None:
  assert sru_file(["#A", "#B"]) == "#A\r\n#B\r\n"
