"""Port of src/lib/bookkeeping/__tests__/verifikat-search.test.ts (22 cases): what a search over verifikat reads in its
needle. verifikatSearchJoins and applyVerifikatSearch built PostgREST joins and filters; verifikat_search_sql is their one
condition, so their cases assert its arms and parameters (the rows they select: test_journal_list_head.py).
"""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.verifikat_search import (
  VerifikatSearch,
  is_bounded_verifikat_scope,
  read_verifikat_query_search,
  read_verifikat_search,
  verifikat_search_params,
  verifikat_search_readings,
  verifikat_search_sql,
)

PERIOD = "period-1"
NEEDLES = ("hyra", "A71", "1930", "0000", "12 500 kr", "10432", "2026-03", "2026-03-15")


def reading(**read: Any) -> VerifikatSearch:
  return VerifikatSearch(**{"voucher": None, "account": None, "amount": None, "dates": None, **read})


NOTHING = reading()


class TestReadVerifikatSearch:
  @pytest.mark.parametrize("needle", ["hyra kvartal 1", "konto 1630", "1630a"])
  def test_reads_plain_text_as_nothing_but_text(self, needle: str) -> None:
    assert read_verifikat_search(needle) == NOTHING

  @pytest.mark.parametrize("needle", ["A71", "a71", "a 71", "A-71", "  A71 "])
  def test_reads_a_voucher_label_in_the_forms_people_type(self, needle: str) -> None:
    assert read_verifikat_search(needle) == reading(voucher=("A", 71))

  @pytest.mark.parametrize(
    ("needle", "amount"),
    [
      ("12 500", "12500"),
      ("12500", "12500"),
      ("12 500,50", "12500.5"),
      ("12500.5", "12500.5"),
      ("12 500 kr", "12500"),
      # The non-breaking space sv-SE formatting writes between thousands.
      ("12\u00a0500,00\u00a0kr", "12500"),
    ],
  )
  def test_reads_an_amount_in_every_form_the_box_promises_to_the_ore(self, needle: str, amount: str) -> None:
    assert read_verifikat_search(needle).amount == Decimal(amount)

  def test_searches_a_magnitude_the_sign_of_a_pasted_amount_is_dropped(self) -> None:
    assert read_verifikat_search("-12500").amount == 12500

  @pytest.mark.parametrize("needle", ["0", "00", "0,00", "0 kr"])
  def test_does_not_read_zero_as_an_amount(self, needle: str) -> None:
    assert read_verifikat_search(needle).amount is None

  def test_does_not_read_a_number_too_long_to_be_an_amount(self) -> None:
    assert read_verifikat_search("99999999999999999999999").amount is None

  def test_reads_four_digits_as_an_account_number_and_as_an_amount(self) -> None:
    assert read_verifikat_search("1930") == reading(account="1930", amount=Decimal(1930))
    # Three or five digits are an amount only.
    assert read_verifikat_search("193") == reading(amount=Decimal(193))
    assert read_verifikat_search("19300") == reading(amount=Decimal(19300))

  def test_reads_one_day(self) -> None:
    assert read_verifikat_search("2026-03-15") == reading(dates=("2026-03-15", "2026-03-15"))

  @pytest.mark.parametrize(("month", "last"), [("2026-03", "31"), ("2026-02", "28"), ("2028-02", "29"), ("2026-12", "31")])
  def test_reads_a_month_as_its_first_to_its_last_day(self, month: str, last: str) -> None:
    assert read_verifikat_search(month).dates == (f"{month}-01", f"{month}-{last}")

  @pytest.mark.parametrize("needle", ["2026-02-31", "2026-13-01", "2026-13", "2026-00", "0202-03-15"])
  def test_does_not_read_a_day_or_a_month_that_does_not_exist(self, needle: str) -> None:
    assert read_verifikat_search(needle).dates is None

  def test_does_not_read_a_bare_year_as_a_date(self) -> None:
    assert read_verifikat_search("2026") == reading(account="2026", amount=Decimal(2026))

  def test_does_not_read_other_date_spellings_which_are_amounts_or_text(self) -> None:
    assert read_verifikat_search("20260315") == reading(amount=Decimal(20260315))
    assert read_verifikat_search("15/3 2026") == NOTHING
    assert read_verifikat_search("2026-3-15") == NOTHING


class TestIsBoundedVerifikatScope:
  def test_is_bounded_by_a_fiscal_period_and_by_nothing_else(self) -> None:
    assert is_bounded_verifikat_scope(PERIOD) is True
    assert is_bounded_verifikat_scope(None) is False
    assert is_bounded_verifikat_scope("") is False


class TestReadVerifikatQuerySearch:
  @pytest.mark.parametrize("needle", ["12 500 kr", "1930", "A71", "2026-03-15", "hyra mars"])
  def test_reads_everything_inside_a_fiscal_period(self, needle: str) -> None:
    assert read_verifikat_query_search(needle, period_id=PERIOD) == read_verifikat_search(needle)

  def test_reads_no_amount_without_one_and_keeps_every_other_reading(self) -> None:
    assert read_verifikat_query_search("12 500 kr", period_id=None) == NOTHING
    assert read_verifikat_query_search("10432", period_id=None) == NOTHING
    # Four digits stay an account number, as they were before amounts were read.
    assert read_verifikat_query_search("1930", period_id=None) == reading(account="1930")
    assert read_verifikat_query_search("A71", period_id=None) == reading(voucher=("A", 71))
    assert read_verifikat_query_search("2026-03", period_id=None).dates == ("2026-03-01", "2026-03-31")


def probes(needle: VerifikatSearch) -> list[str]:
  """The line columns the condition's EXISTS probes read, one entry per probe."""
  sql, _ = verifikat_search_sql("x", needle)
  return ["account" if "account_number" in arm else "amount" for arm in re.findall(r"EXISTS \(.*?\)(?= OR |\)$)", sql)]


class TestVerifikatSearchSql:
  def test_probes_the_lines_once_per_reading_that_looks_at_them(self) -> None:
    assert probes(read_verifikat_search("hyra")) == []
    assert probes(read_verifikat_search("2026-03-15")) == []
    assert probes(read_verifikat_search("12 500")) == ["amount"]
    assert probes(read_verifikat_search("1930")) == ["account", "amount"]
    assert probes(read_verifikat_query_search("1930", period_id=None)) == ["account"]

  @pytest.mark.parametrize("period_id", [PERIOD, None])
  @pytest.mark.parametrize("search", NEEDLES)
  def test_binds_exactly_the_parameters_its_arms_name(self, search: str, period_id: str | None) -> None:
    sql, params = verifikat_search_sql(search, read_verifikat_query_search(search, period_id=period_id))
    named = set(re.findall(r"(?<!:):(vs_\w+)", sql))
    assert named <= set(params)
    # One day binds its end too, which its equality does not name.
    assert set(params) - named <= {"vs_to"}

  def test_leaves_a_number_typed_without_a_fiscal_period_as_the_plain_text_search_it_was(self) -> None:
    sql, params = verifikat_search_sql("10432", read_verifikat_query_search("10432", period_id=None))
    assert sql == "(journal_entries.description ILIKE :vs_pattern)"
    assert params == {"vs_pattern": "%10432%"}

  @pytest.mark.parametrize("period_id", [PERIOD, None])
  @pytest.mark.parametrize("search", NEEDLES)
  def test_reads_a_needle_for_list_verifikat_by_amount_as_it_reads_it_for_the_direct_query(self, search: str, period_id: str | None) -> None:
    needle = read_verifikat_query_search(search, period_id=period_id)
    sql, _ = verifikat_search_sql(search, needle)
    markers = {"voucher": "voucher_series =", "account": "account_number =", "amount": "debit_amount =", "date": "entry_date"}
    direct = ["text", *(name for name, marker in markers.items() if marker in sql)]
    params = verifikat_search_params(search, needle)
    keys = {
      "text": "search_pattern",
      "voucher": "search_voucher_series",
      "account": "search_account",
      "amount": "search_amount",
      "date": "search_date_from",
    }
    assert [name for name, key in keys.items() if params[key] is not None] == direct
    assert verifikat_search_readings(needle) == direct


class TestVerifikatSearchParams:
  NO_SEARCH = dict.fromkeys(
    (
      "search_pattern",
      "search_voucher_series",
      "search_voucher_number",
      "search_account",
      "search_amount",
      "search_date_from",
      "search_date_to",
    )
  )

  def test_passes_every_reading_of_the_needle_as_its_own_parameter(self) -> None:
    def params(search: str, period_id: str | None) -> dict[str, Any]:
      return verifikat_search_params(search, read_verifikat_query_search(search, period_id=period_id))

    assert params("A71", None) == {**self.NO_SEARCH, "search_pattern": "%A71%", "search_voucher_series": "A", "search_voucher_number": 71}
    assert params("1930", PERIOD) == {**self.NO_SEARCH, "search_pattern": "%1930%", "search_account": "1930", "search_amount": 1930}
    assert params("2026-03", None) == {
      **self.NO_SEARCH,
      "search_pattern": "%2026-03%",
      "search_date_from": "2026-03-01",
      "search_date_to": "2026-03-31",
    }

  def test_escapes_like_wildcards_typed_and_reads_an_asterisk_as_a_percent_sign(self) -> None:
    search = "a*b 50%_x"
    assert verifikat_search_params(search, read_verifikat_query_search(search, period_id=None))["search_pattern"] == "%a%b 50\\%\\_x%"

  def test_is_all_none_without_a_search(self) -> None:
    assert verifikat_search_params(None, None) == self.NO_SEARCH
