"""Port of the rest of src/lib/transactions/__tests__/external-id.test.ts (21 of its 31 cases: contentBucketKey,
descriptionsBridge, normalizeImportedDescription, shiftIsoDate and reconcileStableExternalIds; the amountToOre and
buildStableExternalIds cases are test_external_id_stable_ids.py, banking.api.05)."""

from api.transactions.external_id import (
  FALLBACK_DESCRIPTION,
  content_bucket_key,
  descriptions_bridge,
  normalize_imported_description,
  reconcile_stable_external_ids,
  shift_iso_date,
)


class TestContentBucketKey:
  def test_keys_off_date_ore_only_no_description(self) -> None:
    assert content_bucket_key("2024-06-15", -250) == "2024-06-15|-25000"

  def test_matches_a_js_number_against_a_postgrest_numeric_string_for_the_same_amount(self) -> None:
    assert content_bucket_key("2024-06-15", -250) == content_bucket_key("2024-06-15", "-250.00")

  def test_separates_distinct_amounts_and_dates_into_distinct_buckets(self) -> None:
    assert content_bucket_key("2024-06-15", -250) != content_bucket_key("2024-06-15", -100)
    assert content_bucket_key("2024-06-15", -250) != content_bucket_key("2024-06-16", -250)


class TestDescriptionsBridge:
  def test_bridges_prefix_preserving_psd2_enrichment(self) -> None:
    assert descriptions_bridge("KAFFE", "KAFFE  BG 0000000000 Bg-bet. via internet") is True
    assert descriptions_bridge("UTBETALNING Insättning", "UTBETALNING") is True
    assert descriptions_bridge("REF 000000 Europabetalning", "REF 000000") is True

  def test_is_case_and_whitespace_insensitive(self) -> None:
    assert descriptions_bridge("  Mataffär Solna  ", "mataffär solna") is True

  def test_bridges_whitespace_only_rendering_drift_including_a_dropped_space(self) -> None:
    assert descriptions_bridge("2025DEC58 BRANDHEROES\r\nURSPRUNGLIGT BELOPP M M: EUR", "2025DEC58 BRANDHEROES URSPRUNGLIGT BELOPP M M: EUR") is True
    assert descriptions_bridge("005 BaBylissURSPRUNGLIGT BELOPP M M: SEK", "005 BaByliss URSPRUNGLIGT BELOPP M M: SEK") is True
    assert (
      descriptions_bridge(
        "BRANDHEROES APSFAK 008URSPRUNGLIGT BELOPP M M: EUR",
        "BRANDHEROES APSFAK 008 URSPRUNGLIGT BELOPP M M: EUR                 2162943703022614",
      )
      is True
    )

  def test_whitespace_stripping_does_not_bridge_genuinely_distinct_references(self) -> None:
    assert descriptions_bridge("REF-AAAA 1111", "REF-BBBB 2222") is False
    assert descriptions_bridge(" \r\n ", "anything") is False
    assert descriptions_bridge(" \r\n ", "  ") is True

  def test_does_not_bridge_genuinely_distinct_descriptions_sharing_a_date_amount(self) -> None:
    assert descriptions_bridge("REF-AAAA1111", "REF-BBBB2222") is False
    assert descriptions_bridge("PMT.Ref AAA", "PMT.Ref BBB") is False
    assert descriptions_bridge("Coffee", "Lunch") is False

  def test_does_not_let_a_blank_description_wildcard_match_a_described_row(self) -> None:
    assert descriptions_bridge("", "anything") is False
    assert descriptions_bridge("anything", None) is False
    assert descriptions_bridge(None, "") is True


class TestNormalizeImportedDescription:
  def test_maps_empty_whitespace_only_titles_to_the_swedish_neutral(self) -> None:
    assert normalize_imported_description("") == FALLBACK_DESCRIPTION
    assert normalize_imported_description("   ") == FALLBACK_DESCRIPTION
    assert normalize_imported_description(None) == FALLBACK_DESCRIPTION

  def test_maps_the_legacy_english_unknown_sentinel_to_the_swedish_neutral(self) -> None:
    assert normalize_imported_description("Unknown") == FALLBACK_DESCRIPTION
    assert normalize_imported_description("unknown") == FALLBACK_DESCRIPTION
    assert normalize_imported_description("  UNKNOWN  ") == FALLBACK_DESCRIPTION

  def test_preserves_a_real_title_and_trims_surrounding_whitespace(self) -> None:
    assert normalize_imported_description("ICA Maxi Solna") == "ICA Maxi Solna"
    assert normalize_imported_description("  Lön juni  ") == "Lön juni"

  def test_does_not_clobber_a_real_title_that_merely_contains_the_word_unknown(self) -> None:
    assert normalize_imported_description("Unknown Pizza AB") == "Unknown Pizza AB"


class TestShiftIsoDate:
  def test_shifts_a_date_forward_and_backward_by_whole_days(self) -> None:
    assert shift_iso_date("2024-06-15", 1) == "2024-06-16"
    assert shift_iso_date("2024-06-15", -1) == "2024-06-14"
    assert shift_iso_date("2024-06-15", 0) == "2024-06-15"

  def test_crosses_month_and_year_boundaries(self) -> None:
    assert shift_iso_date("2024-06-30", 1) == "2024-07-01"
    assert shift_iso_date("2024-07-01", -1) == "2024-06-30"
    assert shift_iso_date("2025-12-31", 1) == "2026-01-01"
    assert shift_iso_date("2026-01-01", -1) == "2025-12-31"

  def test_handles_the_leap_day_deterministically(self) -> None:
    assert shift_iso_date("2024-02-28", 1) == "2024-02-29"
    assert shift_iso_date("2024-03-01", -1) == "2024-02-29"
    assert shift_iso_date("2025-02-28", 1) == "2025-03-01"


def _id(n: int) -> str:
  return f"eb_SE47_2026-09-21_20000_{n}"


STORED = [{"externalId": _id(0), "desc": "12305999102631"}, {"externalId": _id(1), "desc": "12305999102621"}]


class TestReconcileStableExternalIds:
  def test_gives_a_late_booked_sibling_a_fresh_index_instead_of_a_stored_rows_id(self) -> None:
    ids = reconcile_stable_external_ids(
      [
        {"external_id": _id(0), "description": "12305999102631"},
        {"external_id": _id(1), "description": "12305999102641"},
        {"external_id": _id(2), "description": "12305999102621"},
      ],
      STORED,
    )
    assert ids == [_id(0), _id(2), _id(1)]

  def test_maps_an_unchanged_set_back_onto_the_stored_ids_whatever_the_order(self) -> None:
    ids = reconcile_stable_external_ids(
      [{"external_id": _id(0), "description": "12305999102621"}, {"external_id": _id(1), "description": "12305999102631"}],
      STORED,
    )
    assert ids == [_id(1), _id(0)]

  def test_keeps_the_id_of_a_row_whose_description_drifted_without_bridging(self) -> None:
    ids = reconcile_stable_external_ids([{"external_id": _id(0), "description": "Insättning"}], [{"externalId": _id(0), "desc": "12305999102631"}])
    assert ids == [_id(0)]

  def test_gives_a_late_identical_description_twin_the_next_free_index(self) -> None:
    ids = reconcile_stable_external_ids(
      [{"external_id": _id(0), "description": "Swish"}, {"external_id": _id(1), "description": "Swish"}], [{"externalId": _id(0), "desc": "swish"}]
    )
    assert ids == [_id(0), _id(1)]

  def test_never_pairs_a_stored_row_the_feed_reads_as_not_booked_which_still_holds_its_index(self) -> None:
    # banking.delta.08 (crm#2076): even a bridging description on the same id takes a fresh index.
    stored = [{"externalId": _id(0), "desc": "reservation kortköp", "notBooked": True}]
    assert reconcile_stable_external_ids([{"external_id": _id(0), "description": "Reservation Kortköp"}], stored) == [_id(1)]

  def test_leaves_non_stable_ids_and_families_without_stored_rows_untouched(self) -> None:
    ids = reconcile_stable_external_ids(
      [
        {"external_id": "csv_lunar_ab12cd34", "description": "12305999102621"},
        {"external_id": "eb_SE47_2026-09-22_20000_0", "description": "12305999102621"},
      ],
      [*STORED, {"externalId": "csv_lunar_ab12cd34", "desc": "other"}],
    )
    assert ids == ["csv_lunar_ab12cd34", "eb_SE47_2026-09-22_20000_0"]
