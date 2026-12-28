"""Ports of src/lib/reports/ink3/__tests__/field-table.test.ts and account-mapping.test.ts: the 2026P4 table as derived from
Skatteverket's field-name xls files, and the INK3R mapping held to BAS's kopplingstabell. When BAS publishes a new table: replace
the JSON, run this, fix what it names."""

import re

import pytest
from api.reports.ink3.account_mapping import (
  COUPLING,
  INK3_ACCOUNT_EXTENSIONS,
  FieldTarget,
  Ink3AccountTarget,
  NetTarget,
  ResultTarget,
  ink3_account_target,
  parse_account_spec,
)
from api.reports.ink3.field_table import INK3_FIELD_TABLES, Ink3PeriodNotSupportedError, ink3_beskattningsperiod, resolve_ink3_field_table
from api.reports.ink3.layout import INK3_DERIVED_CODES, INK3_EXCLUSIVE_PAIRS, ink3_layout

TABLE = INK3_FIELD_TABLES["2026P4"]
LAYOUT = ink3_layout(TABLE)


def rutor(*codes: str) -> list[str | None]:
  return [TABLE.by_code[code].ruta for code in codes]


def code_range(first: int, last: int) -> list[str]:
  return [str(code) for code in range(first, last + 1)]


def accounts_in(spec: str) -> list[str]:
  return code_range(*(int(bound) for bound in parse_account_spec(spec)))


class TestProvenance:
  def test_it_records_the_skatteverket_files_it_was_derived_from(self) -> None:
    assert TABLE.beskattningsperiod == "2026P4"
    assert [file["file"] for file in TABLE.source["files"]] == [
      "INK3R_SKV2003-33-02-26-07.xls",
      "INK3S_SKV2003-33-01-26-07.xls",
      "INK3SUF_SKV2003-33-01-26-01.xls",
      "Vardeforrad_2027.xls",
    ]
    assert all(re.fullmatch(r"[0-9a-f]{64}", file["sha256"]) for file in TABLE.source["files"])
    assert "_Nyheter_from_beskattningsperiod_2026P4.zip" in TABLE.source["package"]

  def test_one_row_per_four_digit_code_and_a_definition_for_every_datatyp(self) -> None:
    assert len(TABLE.by_code) == len(TABLE.fields)
    assert [f.code for f in TABLE.fields if not re.fullmatch(r"\d{4}", f.code) or f.datatyp not in TABLE.datatypes] == []


class TestInk3r:
  def test_the_balance_sheet_is_on_5_1_to_5_21(self) -> None:
    assert list(LAYOUT.asset_codes) == code_range(8720, 8730)
    assert list(LAYOUT.equity_liability_codes) == code_range(8735, 8744)
    assert rutor("8720", "8744") == ["5.1", "5.21"]

  def test_the_income_statement_has_the_two_columns_of_the_blankett(self) -> None:
    booked = {*code_range(8650, 8663), *code_range(8750, 8763)}
    columns = {f.code: f.column for f in TABLE.fields if f.blankett == "INK3R" and f.column}
    assert columns == {code: "bokforing" if code in booked else "skattepliktig" for code in columns}

  def test_every_bookkeeping_box_has_a_taxable_twin_except_medlemsavgifter_and_skatt(self) -> None:
    assert rutor(*(code for code, twin in LAYOUT.taxable_twin.items() if twin is None)) == ["6.1", "6.19"]
    assert [LAYOUT.taxable_twin[code] for code in ("8651", "8755", "8761")] == ["8671", "8775", "8781"]
    assert len(LAYOUT.income_statement) == 22

  def test_arets_resultat_is_8663_and_8763_and_not_bas_8665(self) -> None:
    assert rutor("8663", "8763", "8685", "8785") == ["6.20", "6.20", "6.21", "6.21"]
    assert "8665" not in TABLE.by_code


class TestInk3sAndInk3suf:
  def test_6_21_is_carried_to_7_1_and_7_2_and_rows_7_1_to_7_8_sum_by_their_printed_sign(self) -> None:
    assert rutor("8686", "8786", "8695", "8795") == ["7.1", "7.2", "7.9", "7.10"]
    plus = ("8686", "8687", "8688", "8693", "8696", "8689", "8690", "8691")
    order = ["8686", "8786", "8787", "8687", "8788", "8688", "8693", "8696", "8689", "8690", "8789", "8790", "8691"]
    assert list(LAYOUT.surplus_terms.items()) == [(code, 1 if code in plus else -1) for code in order]

  def test_7_5a_is_on_8688_and_the_new_field_8037_takes_any_amount(self) -> None:
    assert rutor("8688", "8037") == ["7.5a", "7.15"]
    assert TABLE.by_code["8037"].datatyp == "Numeriskt_A"
    assert "ingång" in TABLE.notes["8688"]

  def test_ink3suf_lists_income_4_1_to_4_6_and_costs_4_7_to_4_12(self) -> None:
    # The first field of each ruta, as Array.find.
    suf = {f.ruta: f.code for f in reversed(TABLE.fields) if f.blankett == "INK3SUF"}
    assert [suf[f"4.{n}"] for n in range(1, 13)] == ["8640", "8641", "8642", "8643", "8629", "8644", *code_range(8713, 8718)]
    assert (TABLE.by_code["8614"].datatyp, TABLE.by_code["8620"].datatyp) == ("Numeriskt_N", "Str_36")

  def test_every_derived_code_and_exclusive_pair_is_known(self) -> None:
    assert TABLE.by_code.keys() >= INK3_DERIVED_CODES
    for a, b in INK3_EXCLUSIVE_PAIRS:
      assert (TABLE.by_code[a].datatyp, TABLE.by_code[b].datatyp) == ("Str_X", "Str_X")
      assert b in (TABLE.by_code[a].rule or "")


class TestBeskattningsperiod:
  @pytest.mark.parametrize(
    ("end", "period"), [("2026-12-31", "2026P4"), ("2026-09-30", "2026P4"), ("2026-08-31", "2026P3"), ("2026-06-30", "2026P2"), ("2027-04-30", "2027P1")]
  )
  def test_the_period_a_rakenskapsar_belongs_to(self, end: str, period: str) -> None:
    assert ink3_beskattningsperiod(end) == period

  # The 2026P4 edition holds "tills vidare" and its own period table lists 2027P1, 2027P2 and 2027P3.
  @pytest.mark.parametrize("end", ["2026-12-31", "2026-09-30", "2027-01-31", "2027-04-30", "2027-06-30", "2027-08-31"])
  def test_a_covered_rakenskapsar_files_with_the_2026p4_codes(self, end: str) -> None:
    assert resolve_ink3_field_table(end) is TABLE

  def test_the_periods_the_package_lists(self) -> None:
    assert TABLE.covers == ("2026P4", "2027P1", "2027P2", "2027P3")

  def test_no_two_editions_cover_the_same_period(self) -> None:
    covered = [period for table in INK3_FIELD_TABLES.values() for period in table.covers]
    assert len(set(covered)) == len(covered)
    assert all(table.covers[0] == table.beskattningsperiod == edition for edition, table in INK3_FIELD_TABLES.items())

  @pytest.mark.parametrize("end", ["2025-12-31", "2026-06-30", "2026-08-31", "2027-09-30", "2027-12-31"])
  def test_a_period_no_table_covers_is_refused(self, end: str) -> None:
    with pytest.raises(Ink3PeriodNotSupportedError, match=ink3_beskattningsperiod(end)) as refused:
      resolve_ink3_field_table(end)
    assert (refused.value.code, refused.value.supported) == ("TAX_DECL_INK3_PERIOD_NOT_SUPPORTED", ["2026P4", "2027P1", "2027P2", "2027P3"])


class TestTheMappingFollowsTheKopplingstabell:
  def test_every_account_spec_is_parsed(self) -> None:
    assert len(COUPLING["posts"]) == 44
    for post in COUPLING["posts"]:
      for spec in post["accounts"]:
        parse_account_spec(spec)
    assert [parse_account_spec(spec) for spec in ("121x-128x", "10xx", "8865-8869")] == [("1210", "1289"), ("1000", "1099"), ("8865", "8869")]
    with pytest.raises(ValueError, match="Unparsed account spec"):
      parse_account_spec("12xy")

  def test_only_codes_of_the_2026p4_blankett_except_the_superseded_8665(self) -> None:
    for post in COUPLING["posts"]:
      if "supersededBy" in post:
        assert post["code"] == "8665"
        assert set(rutor(*post["supersededBy"])) == {"6.20"}
        continue
      field = TABLE.by_code[post["code"]]
      assert field.blankett == "INK3R"
      assert field.column == "bokforing" or (field.ruta or "").startswith("5."), post["code"]

  def test_every_account_goes_to_its_bas_row_or_is_netted_with_the_twin_row(self) -> None:
    drift = []
    for post in COUPLING["posts"]:
      if "supersededBy" in post:
        continue
      for account in (a for spec in post["accounts"] for a in accounts_in(spec) if a not in INK3_ACCOUNT_EXTENSIONS):
        match ink3_account_target(account):
          case FieldTarget(code) if code == post["code"]:
            pass
          case NetTarget(plus, minus) if post["code"] in (plus, minus):
            pass
          case target:
            drift.append(f"{account}: BAS {post['code']}, ours {target}")
    assert drift == []

  def test_899x_is_left_to_the_computed_result(self) -> None:
    assert {ink3_account_target(account) for account in accounts_in("899x")} == {ResultTarget()}


NAMED: dict[str, Ink3AccountTarget] = {
  **{
    account: FieldTarget(code)
    for account, code in {
      "1930": "8730",
      "1630": "8728",
      "1510": "8727",
      "2069": "8735",
      "2068": "8735",
      "2440": "8742",
      "2510": "8741",
      "2611": "8743",
      "2990": "8744",
      "3010": "8653",
      "3985": "8654",
      "4010": "8750",
      "6991": "8751",
      "7010": "8752",
      "7832": "8753",
      "7740": "8754",
      "8310": "8657",
      "8370": "8757",
      "8410": "8758",
      "8811": "8760",
      "8819": "8659",
      "8820": "8660",
      "8830": "8761",
      "8862": "8761",
      "8866": "8660",
      "8910": "8762",
    }.items()
  },
  "8012": NetTarget("8655", "8755"),
  "8250": NetTarget("8656", "8756"),
  "8810": NetTarget("8659", "8760"),
  "8850": NetTarget("8660", "8761"),
}


class TestNamedAccounts:
  @pytest.mark.parametrize(("account", "target"), NAMED.items())
  def test_the_box_of(self, account: str, target: Ink3AccountTarget) -> None:
    assert ink3_account_target(account) == target

  def test_3901_medlemsavgifter_goes_to_6_1_and_not_to_the_39xx_row(self) -> None:
    assert INK3_ACCOUNT_EXTENSIONS == {"3901": "8650"}
    assert ink3_account_target("3901") == FieldTarget("8650")
    assert rutor("8650") == ["6.1"]
    assert next(p["code"] for p in COUPLING["posts"] if any("3901" in accounts_in(spec) for spec in p["accounts"])) == "8654"

  @pytest.mark.parametrize("account", ["2099", "2010", "7700", "1200", "9999", "123"])
  def test_no_box_for(self, account: str) -> None:
    assert ink3_account_target(account) is None
