"""Bankgirot's BG Max file read (port of src/lib/import/bgmax/__tests__/parser.test.ts, 11 cases)."""

from pathlib import Path

import pytest
from api.payment_files.luhn import format_bankgiro_number
from api.sie.bank_file.parser import parse_bank_file
from api.sie.bgmax.parser import detect_bg_max, parse_bg_max
from api.tests.import_export.bgmax_file import OWN_BG, PAYER_BG_DIGITS, deposit_record, end, opening, payment, record, september_file, start


def test_the_builder_writes_accounteds_own_file() -> None:
  written = Path(__file__).parent / "fixtures/deposit_specification/bgmax_september.txt"
  assert september_file().encode() == written.read_bytes()


class TestDetect:
  def test_knows_a_bg_max_file_by_its_start_record_whatever_the_file_is_called(self) -> None:
    assert detect_bg_max(september_file())
    assert detect_bg_max(f"\ufeff\r\n{september_file()}")
    assert detect_bg_max(f"\ufeff{september_file()}")

  @pytest.mark.parametrize("content", ["Bokföringsdag;Valutadag;Text;Belopp\n2026-09-14;2026-09-14;BG 123-4567;1500,00", "", "01LBIN               01"])
  def test_does_not_take_a_bank_statement_csv_or_an_empty_file_for_one(self, content: str) -> None:
    assert not detect_bg_max(content)


class TestParse:
  def test_reads_each_deposit_with_its_payments(self) -> None:
    result = parse_bg_max(september_file())
    assert (result["issues"], result["test_file"], result["rejected_deposits"]) == ([], False, 0)
    assert (result["date_from"], result["date_to"]) == ("2026-09-14", "2026-09-30")
    assert [(d["date"], d["serial"], d["amount"], d["bankgiro"], len(d["payments"])) for d in result["deposits"]] == [
      ("2026-09-14", "00012", 1500, OWN_BG, 2),
      ("2026-09-15", "00013", 200, OWN_BG, 2),
      ("2026-09-16", "00014", 750, OWN_BG, 1),
      ("2026-09-30", "00015", 999, OWN_BG, 1),
    ]
    first, second = result["deposits"][0]["payments"]
    assert first == {
      "kind": "payment",
      "amount": 500,
      "payer_bankgiro": format_bankgiro_number(PAYER_BG_DIGITS),
      "reference": "10017",
      "reference_code": "2",
      "extra_references": [],
      "message": None,
      "payer_name": "Kund AB",
      "payer_org_number": "5560160680",
      "bgc_serial": "000000000101",
    }
    assert second == {
      "kind": "payment",
      "amount": 1000,
      "payer_bankgiro": None,
      "reference": "Faktura 1002",
      "reference_code": "3",
      "extra_references": ["10025"],
      "message": "Tack för leveransen",
      # The name record's extra field joins the name; the address records are not kept.
      "payer_name": "Bolaget i Norr AB",
      "payer_org_number": None,
      "bgc_serial": "000000000102",
    }
    assert result["deposits"][0]["bank_account"] == "84800000123456"

  def test_signs_a_deduction_against_its_deposit_so_the_payments_always_sum_to_the_deposit(self) -> None:
    deposit = parse_bg_max(september_file())["deposits"][1]
    assert [(p["kind"], p["amount"], p["reference"]) for p in deposit["payments"]] == [("payment", 250, "10033"), ("deduction", -50, "9999")]
    assert sum(p["amount"] for p in deposit["payments"]) == deposit["amount"]

  def test_leaves_out_a_blank_reference(self) -> None:
    assert parse_bg_max(september_file())["deposits"][3]["payments"][0]["reference"] is None

  def test_refuses_a_deposit_whose_payments_do_not_add_up_to_it_and_keeps_the_others(self) -> None:
    lines = [
      start(),
      *(opening(), payment(10000, "10017"), deposit_record("20260914", 1, 20000, 1)),
      *(opening(), payment(30000, "10025"), deposit_record("20260915", 2, 30000, 1)),
      end(2, 0, 0, 2),
    ]
    result = parse_bg_max("\n".join(lines))
    assert ([d["date"] for d in result["deposits"]], result["rejected_deposits"]) == (["2026-09-15"], 1)
    assert [(issue["line"], issue["severity"]) for issue in result["issues"]] == [(4, "error")]

  def test_never_offers_a_test_file_for_attaching(self) -> None:
    result = parse_bg_max(september_file().replace(start(), start("T")))
    assert (result["test_file"], result["deposits"], result["rejected_deposits"]) == (True, [], 4)

  def test_ignores_record_types_it_does_not_know_trimmed_blanks_and_plain_lf_line_ends(self) -> None:
    lines = september_file().split("\r\n")
    lines.insert(3, record("99", (3, "NYTT FÄLT I EN SENARE LAYOUT")))
    result = parse_bg_max("\n".join(line.rstrip() for line in lines))
    assert len(result["deposits"]) == 4
    assert result["deposits"][0]["payments"][0]["payer_name"] == "Kund AB"

  def test_reports_a_truncated_file(self) -> None:
    result = parse_bg_max("\r\n".join(september_file().split("\r\n")[:-2]))
    assert (len(result["deposits"]), result["rejected_deposits"]) == (3, 1)
    assert [issue["severity"] for issue in result["issues"]] == ["error", "warning"]

  def test_warns_when_the_end_record_counts_disagree_with_the_file(self) -> None:
    result = parse_bg_max(september_file().replace(end(5, 1, 1, 4), end(9, 1, 1, 4)))
    assert len(result["deposits"]) == 4
    assert [issue["severity"] for issue in result["issues"]] == ["warning"]


def test_the_bank_statement_parser_would_read_no_rows_from_a_bg_max_file() -> None:
  assert parse_bank_file(september_file(), "BGMAX.txt")["transactions"] == []
