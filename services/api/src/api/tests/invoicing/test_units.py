"""src/lib/invoices/__tests__/units.test.ts and unit-labels.test.ts (invoicing.api.13): the unit vocabulary
(api.invoices.units) and the English unit labels of a document (api.invoices.pdf_parts.unit_label)."""

from api.invoices.pdf_parts import unit_label
from api.invoices.peppol_bis_billing import UNIT_CODES
from api.invoices.units import (
  UNIT_MAX_LENGTH,
  UNIT_NAMES,
  UNIT_SUGGESTIONS,
  custom_unit_outcome,
  is_unit_suggestion,
  normalize_custom_unit,
  unit_name,
  unit_picker_options,
)

# Units whose code is the same word in English, so unit_label passes them through on an English invoice.
INTERNATIONAL_UNITS = {"km", "kg", "m", "l", "m3"}


class TestUnitSuggestions:
  def test_offers_liter_the_unit_issue_2611_was_about(self) -> None:
    assert "l" in UNIT_SUGGESTIONS

  def test_keeps_the_units_the_editors_offered_before_the_list_grew(self) -> None:
    for unit in ["st", "tim", "dag", "månad", "km", "kg", "l"]:
      assert unit in UNIT_SUGGESTIONS

  def test_opens_with_the_most_used_units(self) -> None:
    assert list(UNIT_SUGGESTIONS[:3]) == ["st", "tim", "dag"]

  def test_offers_length_area_volume_and_longer_periods(self) -> None:
    for unit in ["m", "kvm", "m3", "vecka", "år"]:
      assert unit in UNIT_SUGGESTIONS

  def test_has_no_duplicates_and_no_stray_whitespace(self) -> None:
    assert len(set(UNIT_SUGGESTIONS)) == len(UNIT_SUGGESTIONS)
    for unit in UNIT_SUGGESTIONS:
      assert unit == unit.strip()
      assert len(unit) > 0

  def test_fits_the_length_the_api_accepts(self) -> None:
    assert UNIT_MAX_LENGTH == 32
    for unit in UNIT_SUGGESTIONS:
      assert len(unit) <= UNIT_MAX_LENGTH

  def test_exports_every_suggested_unit_through_peppol(self) -> None:
    # A unit we suggest but cannot map to a UN/ECE Rec 20 code would fail the e-invoice with UNIT_UNSUPPORTED.
    for unit in UNIT_SUGGESTIONS:
      assert UNIT_CODES.get(unit), f'no Peppol unit code for "{unit}"'
    assert UNIT_CODES["l"] == "LTR"
    assert UNIT_CODES["m"] == "MTR"
    assert UNIT_CODES["kvm"] == "MTK"
    assert UNIT_CODES["m3"] == "MTQ"
    assert UNIT_CODES["vecka"] == "WEE"
    assert UNIT_CODES["år"] == "ANN"

  def test_renders_on_an_english_invoice_without_leaking_a_swedish_word(self) -> None:
    for unit in UNIT_SUGGESTIONS:
      label = unit_label(unit, "en")
      assert len(label) > 0
      if unit in INTERNATIONAL_UNITS:
        assert label == unit
      else:
        assert label != unit, f'"{unit}" prints untranslated on an English invoice'


class TestUnitNames:
  def test_names_every_suggested_unit_in_both_languages(self) -> None:
    for unit in UNIT_SUGGESTIONS:
      assert len(UNIT_NAMES[unit]["sv"]) > 0, f'no Swedish name for "{unit}"'
      assert len(UNIT_NAMES[unit]["en"]) > 0, f'no English name for "{unit}"'

  def test_prints_the_plain_swedish_name_beside_the_code(self) -> None:
    assert unit_name("st", "sv") == "styck"
    assert unit_name("tim", "sv") == "timmar"
    assert unit_name("månad", "sv") == "månader"
    assert unit_name("l", "sv") == "liter"
    assert unit_name("kvm", "sv") == "kvadratmeter"

  def test_follows_the_interface_language(self) -> None:
    assert unit_name("st", "en") == "pieces"
    assert unit_name("kvm", "en") == "square metres"
    # Any locale that is not English reads Swedish, the product default.
    assert unit_name("st", "de") == "styck"

  def test_prints_nothing_when_the_name_only_repeats_the_code(self) -> None:
    assert unit_name("år", "sv") is None
    assert unit_name("år", "en") == "years"

  def test_prints_nothing_for_a_unit_we_do_not_suggest(self) -> None:
    assert unit_name("pkt", "sv") is None
    assert unit_name("", "sv") is None
    assert unit_name("ST", "sv") is None

  def test_recognises_only_exact_suggested_codes(self) -> None:
    assert is_unit_suggestion("st") is True
    assert is_unit_suggestion(" st") is False
    assert is_unit_suggestion("St") is False


class TestUnitPickerOptions:
  def test_lists_every_suggestion_for_a_field_holding_a_suggested_unit(self) -> None:
    assert unit_picker_options("st") == list(UNIT_SUGGESTIONS)
    assert unit_picker_options("l") == list(UNIT_SUGGESTIONS)

  def test_lists_every_suggestion_for_an_empty_field(self) -> None:
    assert unit_picker_options("") == list(UNIT_SUGGESTIONS)
    assert unit_picker_options(None) == list(UNIT_SUGGESTIONS)
    assert unit_picker_options("   ") == list(UNIT_SUGGESTIONS)

  def test_puts_a_stored_unit_we_do_not_suggest_first_so_it_shows_as_current(self) -> None:
    assert unit_picker_options("pkt") == ["pkt", *UNIT_SUGGESTIONS]
    assert unit_picker_options(" pkt ") == ["pkt", *UNIT_SUGGESTIONS]

  def test_keeps_an_earlier_custom_unit_pickable_after_switching_away(self) -> None:
    assert unit_picker_options("st", ["pkt"]) == ["pkt", *UNIT_SUGGESTIONS]
    assert unit_picker_options("förp", ["pkt"]) == ["förp", "pkt", *UNIT_SUGGESTIONS]

  def test_never_lists_a_unit_twice(self) -> None:
    assert unit_picker_options("pkt", ["pkt", "st", ""]) == ["pkt", *UNIT_SUGGESTIONS]


class TestNormalizeCustomUnit:
  def test_trims_and_collapses_whitespace(self) -> None:
    assert normalize_custom_unit("  rulle ") == "rulle"
    assert normalize_custom_unit("per   person") == "per person"

  def test_returns_empty_for_blank_input_so_nothing_is_committed(self) -> None:
    assert normalize_custom_unit("") == ""
    assert normalize_custom_unit("   ") == ""

  def test_never_shortens_a_long_unit_into_a_different_word(self) -> None:
    long = "x" * (UNIT_MAX_LENGTH + 10)
    assert normalize_custom_unit(long) == long


class TestCustomUnitOutcome:
  def test_commits_the_typed_unit_when_the_list_closes_without_enter(self) -> None:
    # PH 180: typing "EUR" and clicking outside used to drop it without a word.
    assert custom_unit_outcome("EUR", "close") == {"action": "commit", "unit": "EUR"}

  def test_commits_on_enter_as_before(self) -> None:
    assert custom_unit_outcome("EUR", "enter") == {"action": "commit", "unit": "EUR"}

  def test_discards_the_typed_unit_on_escape(self) -> None:
    assert custom_unit_outcome("EUR", "escape") == {"action": "close"}
    assert custom_unit_outcome("x" * (UNIT_MAX_LENGTH + 1), "escape") == {"action": "close"}

  def test_commits_the_normalized_text(self) -> None:
    assert custom_unit_outcome("  per   person ", "close") == {"action": "commit", "unit": "per person"}

  def test_never_commits_blank_text_so_closing_keeps_the_unit_the_field_had(self) -> None:
    for blank in ("", "   ", " \t "):
      assert custom_unit_outcome(blank, "close") == {"action": "close"}

  def test_does_nothing_on_enter_in_an_empty_field(self) -> None:
    for blank in ("", "   "):
      assert custom_unit_outcome(blank, "enter") == {"action": "keep_open", "invalid": False}

  def test_accepts_exactly_the_length_the_api_takes(self) -> None:
    longest = "x" * UNIT_MAX_LENGTH
    assert custom_unit_outcome(longest, "close") == {"action": "commit", "unit": longest}
    # Surrounding whitespace does not count against the limit.
    assert custom_unit_outcome(f"  {longest}  ", "enter") == {"action": "commit", "unit": longest}

  def test_keeps_the_list_open_on_text_over_the_limit_instead_of_truncating_it(self) -> None:
    long = "x" * (UNIT_MAX_LENGTH + 1)
    assert custom_unit_outcome(long, "close") == {"action": "keep_open", "invalid": True}
    assert custom_unit_outcome(long, "enter") == {"action": "keep_open", "invalid": True}

  def test_counts_the_limit_in_utf16_code_units_as_length_did(self) -> None:
    # Port-only: 16 emoji are 32 units, 17 are 34.
    assert custom_unit_outcome("📦" * 16, "close") == {"action": "commit", "unit": "📦" * 16}
    assert custom_unit_outcome("📦" * 17, "close") == {"action": "keep_open", "invalid": True}


class TestUnitLabelWithAQuantity:
  """crm#1480: the PDF printed "2 dag" and "2 day": the unit never saw the quantity."""

  def test_puts_a_written_out_swedish_unit_in_the_plural_unless_the_quantity_is_one(self) -> None:
    assert unit_label("dag", "sv", 2) == "dagar"
    assert unit_label("dag", "sv", 1) == "dag"
    assert unit_label("månad", "sv", 3) == "månader"
    assert unit_label("vecka", "sv", 0.5) == "veckor"
    assert unit_label("dag", "sv", 0) == "dagar"
    # A credit note row takes back one day.
    assert unit_label("dag", "sv", -1) == "dag"
    assert unit_label("dag", "sv", -2) == "dagar"

  def test_does_the_same_in_english(self) -> None:
    assert unit_label("dag", "en", 2) == "days"
    assert unit_label("dag", "en", 1) == "day"
    assert unit_label("månad", "en", 12) == "months"
    assert unit_label("mån", "en", 2) == "months"
    assert unit_label("vecka", "en", 1.5) == "weeks"
    assert unit_label("år", "en", 2) == "years"

  def test_inflects_a_stored_word_in_its_own_language_either_way_round(self) -> None:
    assert unit_label("hour", "sv", 8) == "hours"
    assert unit_label("piece", "en", 3) == "pieces"
    assert unit_label("timmar", "sv", 1) == "timme"
    assert unit_label("days", "en", 1) == "day"

  def test_keeps_abbreviations_and_words_without_a_plural_form_unchanged(self) -> None:
    for unit in ("tim", "km", "st", "mån", "kg", "kvm", "år", "meter", "paket"):
      assert unit_label(unit, "sv", 2) == unit
    assert unit_label("st", "en", 2) == "pcs"
    assert unit_label("tim", "en", 2) == "h"

  def test_keeps_a_leading_capital(self) -> None:
    assert unit_label("Dag", "sv", 2) == "Dagar"
    assert unit_label(" Dag ", "sv", 1) == "Dag"


class TestUnitLabel:
  def test_maps_the_editor_units_to_english_on_an_english_document(self) -> None:
    assert unit_label("st", "en") == "pcs"
    assert unit_label("tim", "en") == "h"
    assert unit_label("dag", "en") == "day"
    assert unit_label("månad", "en") == "month"
    assert unit_label("vecka", "en") == "week"
    assert unit_label("år", "en") == "year"
    assert unit_label("kvm", "en") == "m2"

  def test_leaves_units_that_are_the_same_in_both_languages_alone(self) -> None:
    assert unit_label("km", "en") == "km"
    assert unit_label("kg", "en") == "kg"
    assert unit_label("m", "en") == "m"
    assert unit_label("m3", "en") == "m3"

  def test_prints_a_swedish_document_exactly_as_stored(self) -> None:
    assert unit_label("st", "sv") == "st"
    assert unit_label("tim", "sv") == "tim"

  def test_passes_user_typed_units_through_untouched(self) -> None:
    assert unit_label("paket", "en") == "paket"
    assert unit_label("m2", "en") == "m2"

  def test_matches_case_and_whitespace_insensitively(self) -> None:
    assert unit_label(" St ", "en") == "pcs"
    assert unit_label("TIM", "en") == "h"

  def test_tolerates_a_missing_unit(self) -> None:
    assert unit_label(None, "en") == ""
    assert unit_label(None, "sv") == ""
    assert unit_label(None, "sv", 2) == ""
