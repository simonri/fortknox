"""Port of src/lib/bookkeeping/__tests__/voucher-series-resolver.test.ts (48 cases): api.bookkeeping.voucher_series_resolver.

The skattekonto letter inherited from system, the hyphenated voucher form and the A-Z picker list are
voucher-series-resolver.ts at f55bc8614 (bookkeeping.delta.23): strict xfails until it lands. The picker cases with
extra letters, gone there, stay until the parameter goes.

The TS imports JournalEntrySourceTypeSchema.options from lib/api/schemas; its Python counterpart is
api.common.api_schemas.enums.JOURNAL_ENTRY_SOURCE_TYPES.
"""

from typing import Any

from api.bookkeeping.voucher_series_resolver import (
  STANDARD_VOUCHER_SERIES_MAP,
  VOUCHER_SERIES_PRESETS,
  apply_default_series_to_map,
  build_voucher_series_options,
  format_voucher,
  is_standard_voucher_series_map,
  parse_voucher,
  resolve_default_series_for_source,
  voucher_series_label,
)
from api.common.api_schemas.enums import JOURNAL_ENTRY_SOURCE_TYPES
from api.tests.port_manifest import behind_pin

RESOLVER = "src/lib/bookkeeping/voucher-series-resolver.ts"
INHERITED_HEAD = behind_pin("files", RESOLVER, "tax_account resolves to the system letter (bookkeeping.delta.23)")
SEPARATOR_HEAD = behind_pin("files", RESOLVER, "formatVoucher takes a separator (bookkeeping.delta.23)")
OPTIONS_HEAD = behind_pin("files", RESOLVER, "the picker offers every letter A-Z (bookkeeping.delta.23)")


def settings_with(**letters: str) -> dict[str, Any]:
  return {"default_voucher_series_per_source_type": letters}


# The head signatures, untyped: the port at the previous pin takes other arguments.
head_options: Any = build_voucher_series_options
head_format: Any = format_voucher


class TestResolveDefaultSeriesForSource:
  def test_returns_a_when_settings_is_null(self) -> None:
    assert resolve_default_series_for_source(None, "manual") == "A"

  def test_returns_a_when_settings_is_undefined(self) -> None:
    # JS undefined and null both arrive as None.
    assert resolve_default_series_for_source(None, "manual") == "A"

  def test_returns_a_when_the_map_is_missing_entirely(self) -> None:
    assert resolve_default_series_for_source({"default_voucher_series_per_source_type": None}, "manual") == "A"

  def test_returns_a_when_the_source_type_is_not_in_the_map(self) -> None:
    assert resolve_default_series_for_source({"default_voucher_series_per_source_type": {"manual": "A"}}, "supplier_invoice_registered") == "A"

  def test_returns_the_configured_letter_for_a_known_source_type(self) -> None:
    settings = {"default_voucher_series_per_source_type": {"manual": "A", "supplier_invoice_registered": "B", "salary_payment": "C"}}
    assert resolve_default_series_for_source(settings, "supplier_invoice_registered") == "B"
    assert resolve_default_series_for_source(settings, "salary_payment") == "C"

  def test_resolves_tax_account_from_the_company_map_and_defaults_to_a(self) -> None:
    assert resolve_default_series_for_source(settings_with(tax_account="S"), "tax_account") == "S"
    assert resolve_default_series_for_source(None, "tax_account") == "A"
    assert resolve_default_series_for_source(settings_with(manual="B"), "tax_account") == "A"

  @INHERITED_HEAD
  def test_resolves_tax_account_to_the_system_letter_for_a_map_saved_before_tax_account_existed(self) -> None:
    # Skattekonto bookings were 'system' until #172: a company that moved system to S keeps its skattekonto in S.
    assert resolve_default_series_for_source(settings_with(manual="A", system="S"), "tax_account") == "S"
    assert resolve_default_series_for_source({"manual": "A", "system": "S"}, "tax_account") == "S"
    # An own Skattekonto letter wins over the system one.
    assert resolve_default_series_for_source(settings_with(system="S", tax_account="T"), "tax_account") == "T"
    # An invalid own letter falls through to system, an invalid system letter to A.
    assert resolve_default_series_for_source(settings_with(system="S", tax_account="x"), "tax_account") == "S"
    assert resolve_default_series_for_source(settings_with(system="ss"), "tax_account") == "A"

  def test_does_not_let_other_source_types_inherit_the_system_letter(self) -> None:
    legacy = settings_with(system="S")
    assert resolve_default_series_for_source(legacy, "manual") == "A"
    assert resolve_default_series_for_source(legacy, "vat_settlement") == "A"
    assert resolve_default_series_for_source(legacy, "system") == "S"

  def test_accepts_a_bare_map(self) -> None:
    assert resolve_default_series_for_source({"manual": "A", "supplier_invoice_registered": "B"}, "supplier_invoice_registered") == "B"

  def test_rejects_invalid_values_and_falls_back_to_a(self) -> None:
    for value in ("lowercase", "AB", "", "1"):
      assert resolve_default_series_for_source({"default_voucher_series_per_source_type": {"manual": value}}, "manual") == "A"


class TestApplyDefaultSeriesToMap:
  def test_moves_types_following_the_old_default_onto_the_new_default(self) -> None:
    result = apply_default_series_to_map({"manual": "A", "invoice_paid": "A", "invoice_cash_payment": "A"}, "A", "V")
    assert result == {"manual": "V", "invoice_paid": "V", "invoice_cash_payment": "V"}

  def test_preserves_explicit_per_type_overrides(self) -> None:
    result = apply_default_series_to_map({"manual": "A", "supplier_invoice_paid": "B", "salary_payment": "C"}, "A", "V")
    assert result == {"manual": "V", "supplier_invoice_paid": "B", "salary_payment": "C"}

  def test_does_not_mutate_the_input_map(self) -> None:
    input_ = {"manual": "A", "invoice_paid": "A"}
    apply_default_series_to_map(input_, "A", "V")
    assert input_ == {"manual": "A", "invoice_paid": "A"}

  def test_returns_an_empty_map_when_given_null_or_undefined(self) -> None:
    assert apply_default_series_to_map(None, "A", "V") == {}

  def test_is_a_no_op_on_values_when_old_and_new_default_are_equal(self) -> None:
    assert apply_default_series_to_map({"manual": "A", "supplier_invoice_paid": "B"}, "A", "A") == {"manual": "A", "supplier_invoice_paid": "B"}


class TestFormatVoucher:
  def test_formats_series_and_number_for_a_posted_entry(self) -> None:
    assert format_voucher({"voucher_series": "A", "voucher_number": 1}) == "A1"
    assert format_voucher({"voucher_series": "B", "voucher_number": 12}) == "B12"

  def test_returns_hyphen_for_null_voucher_number(self) -> None:
    assert format_voucher({"voucher_series": "A", "voucher_number": None}) == "-"

  def test_returns_hyphen_for_voucher_number_0(self) -> None:
    assert format_voucher({"voucher_series": "A", "voucher_number": 0}) == "-"

  def test_falls_back_to_series_a_when_series_is_null(self) -> None:
    assert format_voucher({"voucher_series": None, "voucher_number": 5}) == "A5"

  def test_uppercases_the_series(self) -> None:
    assert format_voucher({"voucher_series": "b", "voucher_number": 3}) == "B3"


@SEPARATOR_HEAD
def test_format_voucher_gives_the_hyphenated_form_only_when_asked() -> None:
  # For the v1 fields documented as "A-12".
  assert head_format({"voucher_series": "A", "voucher_number": 12}, separator="-") == "A-12"
  assert head_format({"voucher_series": None, "voucher_number": 7}, separator="-") == "A-7"
  assert head_format({"voucher_series": "A", "voucher_number": 0}, separator="-") == "-"


class TestParseVoucher:
  def test_parses_a_well_formed_label(self) -> None:
    assert parse_voucher("A1") == ("A", 1)
    assert parse_voucher("B12") == ("B", 12)

  def test_round_trips_with_format_voucher(self) -> None:
    assert parse_voucher(format_voucher({"voucher_series": "C", "voucher_number": 42})) == ("C", 42)

  def test_uppercases_and_trims_input(self) -> None:
    assert parse_voucher("  a5 ") == ("A", 5)

  def test_accepts_one_space_or_hyphen_between_series_and_number(self) -> None:
    assert parse_voucher("A 209") == ("A", 209)
    assert parse_voucher("A-209") == ("A", 209)
    assert parse_voucher("a-1") == ("A", 1)

  def test_returns_null_for_malformed_input(self) -> None:
    for value in ("", "-", "123", "AA1", "A0", "A--1", "A  1"):
      assert parse_voucher(value) is None

  def test_reads_the_number_as_a_double_like_parse_int(self) -> None:
    # parseInt('9' * 400) is Infinity, so parseVoucher returns null; past 4300 digits Python's int() would raise.
    assert parse_voucher("A" + "9" * 400) is None
    assert parse_voucher("A" + "9" * 5000) is None
    assert parse_voucher("A99999999999999999") == ("A", 10**17)
    assert parse_voucher("A9007199254740993") == ("A", 2**53)


class TestVoucherSeriesPresets:
  def test_offers_the_conventional_swedish_series_in_a_stable_order(self) -> None:
    assert [p["letter"] for p in VOUCHER_SERIES_PRESETS] == list("ABCDEFGHIJKLM")

  def test_gives_every_preset_a_non_empty_label(self) -> None:
    for preset in VOUCHER_SERIES_PRESETS:
      assert len(preset["label"]) > 0

  def test_uses_letters_the_resolver_accepts_as_a_series(self) -> None:
    for preset in VOUCHER_SERIES_PRESETS:
      assert resolve_default_series_for_source({"manual": preset["letter"]}, "manual") == preset["letter"]


class TestVoucherSeriesLabel:
  def test_describes_a_preset_letter(self) -> None:
    assert voucher_series_label("A") == "Redovisning"
    assert voucher_series_label("B") == "Kundfakturor"
    assert voucher_series_label("K") == "Lön"

  def test_returns_an_empty_string_for_a_letter_with_no_preset_meaning(self) -> None:
    assert voucher_series_label("N") == ""
    assert voucher_series_label("Z") == ""
    assert voucher_series_label("") == ""

  def test_lets_the_company_name_beat_the_preset_in_place(self) -> None:
    assert voucher_series_label("L", {"L": "Lön"}) == "Lön"
    assert voucher_series_label("L", {"L": " Lön "}) == "Lön"

  def test_names_a_letter_with_no_preset_when_the_company_has_named_it(self) -> None:
    assert voucher_series_label("N", {"N": "Utlägg"}) == "Utlägg"

  def test_falls_back_to_the_preset_when_the_company_name_is_empty_or_missing(self) -> None:
    assert voucher_series_label("K", {"K": ""}) == "Lön"
    assert voucher_series_label("K", {"K": "   "}) == "Lön"
    assert voucher_series_label("K", {}) == "Lön"
    assert voucher_series_label("K", None) == "Lön"
    assert voucher_series_label("N", {"K": "x"}) == ""


def _letters(options: list[dict[str, str]]) -> str:
  return "".join(o["letter"] for o in options)


def _find(options: list[dict[str, str]], letter: str) -> dict[str, str] | None:
  return next((o for o in options if o["letter"] == letter), None)


class TestBuildVoucherSeriesOptions:
  def test_offers_the_presets_first_in_their_fixed_order_with_preset_labels(self) -> None:
    options = build_voucher_series_options(None, [])
    assert _letters(options) == "ABCDEFGHIJKLM"
    assert options[0] == {"letter": "A", "label": "Redovisning"}

  def test_appends_extra_letters_once_sorted_after_the_presets(self) -> None:
    options = build_voucher_series_options(None, ["Z", "N", "N", "A"])
    assert _letters(options) == "ABCDEFGHIJKLMNZ"
    assert _find(options, "N") == {"letter": "N", "label": ""}

  def test_drops_anything_that_is_not_a_single_uppercase_letter(self) -> None:
    options = build_voucher_series_options(None, ["", None, None, "ab", "n", 7, " "])
    assert _letters(options) == "ABCDEFGHIJKLM"

  def test_applies_company_names_to_presets_in_place_and_lists_named_non_preset_letters(self) -> None:
    options = build_voucher_series_options({"L": "Lön", "N": "Utlägg"}, [])
    assert _find(options, "L") == {"letter": "L", "label": "Lön"}
    assert _find(options, "K") == {"letter": "K", "label": "Lön"}
    assert _find(options, "N") == {"letter": "N", "label": "Utlägg"}
    assert _letters(options) == "ABCDEFGHIJKLMN"

  def test_ignores_malformed_keys_in_the_label_map(self) -> None:
    assert _letters(build_voucher_series_options({"ab": "x", "n": "y", "": "z"}, [])) == "ABCDEFGHIJKLM"


@OPTIONS_HEAD
class TestBuildVoucherSeriesOptionsAtHead:
  def test_offers_the_presets_first_in_their_fixed_order_with_preset_labels(self) -> None:
    options = head_options(None)
    assert options[: len(VOUCHER_SERIES_PRESETS)] == [{"letter": p["letter"], "label": p["label"]} for p in VOUCHER_SERIES_PRESETS]
    assert options[0] == {"letter": "A", "label": "Redovisning"}

  def test_then_offers_every_other_single_letter_a_to_z_once_each_in_alphabetical_order(self) -> None:
    letters = [o["letter"] for o in head_options(None)]
    assert len(letters) == 26
    assert len(set(letters)) == 26
    assert "".join(letters[len(VOUCHER_SERIES_PRESETS) :]) == "NOPQRSTUVWXYZ"
    assert all(len(letter) == 1 and "A" <= letter <= "Z" for letter in letters)

  def test_leaves_a_letter_without_preset_or_company_name_unlabelled(self) -> None:
    options = head_options(None)
    assert _find(options, "S") == {"letter": "S", "label": ""}
    assert _find(options, "Z") == {"letter": "Z", "label": ""}

  def test_applies_company_names_to_presets_and_to_the_other_letters_in_place(self) -> None:
    options = head_options({"L": "Lön", "S": "Skatteverket"})
    assert _find(options, "L") == {"letter": "L", "label": "Lön"}
    assert _find(options, "K") == {"letter": "K", "label": "Lön"}
    assert _find(options, "S") == {"letter": "S", "label": "Skatteverket"}
    # A name never moves a letter: the order stays presets first, then A-Z.
    assert _letters(options) == _letters(head_options(None))

  def test_never_offers_anything_but_a_single_uppercase_letter_whatever_the_label_map_holds(self) -> None:
    options = head_options({"ab": "x", "n": "y", "": "z", "SKV": "w"})
    assert _letters(options) == _letters(head_options(None))
    assert _find(options, "N") == {"letter": "N", "label": ""}

  def test_offers_every_letter_the_resolver_accepts_as_a_series(self) -> None:
    for option in head_options(None):
      assert resolve_default_series_for_source({"manual": option["letter"]}, "manual") == option["letter"]


class TestStandardVoucherSeriesMap:
  @behind_pin("files", "src/lib/bookkeeping/voucher-series-resolver.ts", "the pin's new journal source types (lib/api/schemas.ts)")
  def test_assigns_a_letter_to_every_journal_source_type(self) -> None:
    assert sorted(STANDARD_VOUCHER_SERIES_MAP) == sorted(JOURNAL_ENTRY_SOURCE_TYPES)

  def test_only_uses_letters_the_presets_name(self) -> None:
    for letter in set(STANDARD_VOUCHER_SERIES_MAP.values()):
      assert len(letter) == 1 and "A" <= letter <= "Z"
      assert voucher_series_label(letter) != ""

  def test_keeps_manual_entries_and_bank_transactions_in_a(self) -> None:
    assert STANDARD_VOUCHER_SERIES_MAP["manual"] == "A"
    assert STANDARD_VOUCHER_SERIES_MAP["bank_transaction"] == "A"

  def test_separates_the_reskontra_lon_moms_periodisering_and_bokslut_flows(self) -> None:
    expected = {
      "invoice_created": "B",
      "invoice_paid": "C",
      "invoice_cash_payment": "C",
      "supplier_invoice_registered": "D",
      "supplier_invoice_paid": "E",
      "supplier_invoice_cash_payment": "E",
      "accrual": "H",
      "year_end": "I",
      "salary_payment": "K",
      "vat_settlement": "M",
    }
    for source_type, letter in expected.items():
      assert STANDARD_VOUCHER_SERIES_MAP[source_type] == letter

  def test_books_each_type_of_a_fresh_company_in_its_series_and_an_override_still_wins(self) -> None:
    fresh = {"default_voucher_series_per_source_type": {**STANDARD_VOUCHER_SERIES_MAP}}
    assert resolve_default_series_for_source(fresh, "invoice_created") == "B"
    assert resolve_default_series_for_source(fresh, "salary_payment") == "K"
    assert resolve_default_series_for_source(fresh, "manual") == "A"
    overridden = {"default_voucher_series_per_source_type": {**STANDARD_VOUCHER_SERIES_MAP, "invoice_created": "F"}}
    assert resolve_default_series_for_source(overridden, "invoice_created") == "F"

  def test_never_reaches_an_existing_company(self) -> None:
    existing = {"default_voucher_series_per_source_type": dict.fromkeys(JOURNAL_ENTRY_SOURCE_TYPES, "A")}
    for source_type in JOURNAL_ENTRY_SOURCE_TYPES:
      assert resolve_default_series_for_source(existing, source_type) == "A"
    assert resolve_default_series_for_source({"default_voucher_series_per_source_type": {"manual": "A"}}, "expense_payout") == "A"


class TestIsStandardVoucherSeriesMap:
  def test_is_true_for_the_standard_set_and_for_a_superset_that_adds_an_unknown_key(self) -> None:
    assert is_standard_voucher_series_map({**STANDARD_VOUCHER_SERIES_MAP}) is True
    assert is_standard_voucher_series_map({**STANDARD_VOUCHER_SERIES_MAP, "future_type": "Q"}) is True

  def test_is_false_when_one_type_deviates_when_a_type_is_missing_and_for_no_map(self) -> None:
    assert is_standard_voucher_series_map({**STANDARD_VOUCHER_SERIES_MAP, "salary_payment": "L"}) is False
    partial = {**STANDARD_VOUCHER_SERIES_MAP}
    del partial["storno"]
    assert is_standard_voucher_series_map(partial) is False
    assert is_standard_voucher_series_map(None) is False
    assert is_standard_voucher_series_map({}) is False
