"""Port of lib/bookkeeping/__tests__/charset-repair.test.ts (23 cases)."""

from api.bookkeeping.charset_repair import (
  REPLACEMENT_CHAR,
  RepairResult,
  deaccent,
  has_cp1252_artifact,
  has_lost_byte,
  has_mojibake_signature,
  is_clean,
  resolve_correct_name,
  reverse_cp437_mojibake,
  reverse_mojibake,
)


class TestDeaccent:
  def test_strips_swedish_diacritics_preserving_case_and_other_chars(self) -> None:
    assert deaccent("Utgående moms försäljning inom Sverige, 25%") == "Utgaende moms forsaljning inom Sverige, 25%"
    assert deaccent("Övriga bankkonton") == "Ovriga bankkonton"
    assert deaccent("Årets resultat") == "Arets resultat"
    assert deaccent("Löner") == "Loner"
    assert deaccent("HEMKÖP LINNÉ") == "HEMKOP LINNE"

  def test_is_a_no_op_on_already_ascii_names(self) -> None:
    assert deaccent("Kassa") == "Kassa"


class TestReverseMojibake:
  # Real prod fixtures (chart_of_accounts).
  def test_recovers_lowercase_aao(self) -> None:
    assert reverse_mojibake("FÃ¶retagskonto / checkkonto") == "Företagskonto / checkkonto"
    assert reverse_mojibake("LeverantÃ¶rsskulder") == "Leverantörsskulder"
    assert reverse_mojibake("UtgÃ¥ende moms fÃ¶rsÃ¤ljning inom Sverige, 25%") == "Utgående moms försäljning inom Sverige, 25%"

  def test_recovers_uppercase_aao_cp1252_punctuation_continuation_bytes(self) -> None:
    assert reverse_mojibake("Ã–vriga bankkonton") == "Övriga bankkonton"
    assert reverse_mojibake("Ã…rets resultat") == "Årets resultat"

  def test_recovers_custom_non_bas_names_losslessly(self) -> None:
    assert reverse_mojibake("LÃ¥n frÃ¥n nÃ¤rstÃ¥ende personer, lÃ¥ngfristig del") == "Lån från närstående personer, långfristig del"

  def test_returns_none_for_already_correct_names(self) -> None:
    assert reverse_mojibake("Företagskonto") is None  # ö alone isn't valid double-encoding
    assert reverse_mojibake("Kassa") == "Kassa"  # pure ASCII round-trips to itself


class TestReverseCp437Mojibake:
  # Real prod fixtures: CP437 SIE diacritic bytes rendered as CP1252 specials.
  def test_recovers_from_c1_specials(self) -> None:
    assert reverse_cp437_mojibake("F”rmedlad frakt") == "Förmedlad frakt"  # ö (0x94 -> ”)
    assert reverse_cp437_mojibake("™vriga fastighetskostnader, ej avdragsgilla") == "Övriga fastighetskostnader, ej avdragsgilla"
    assert reverse_cp437_mojibake("V„rdef”r„ndring kapitalf”rs„kring") == "Värdeförändring kapitalförsäkring"
    assert reverse_cp437_mojibake("p† arvoden") == "på arvoden"  # å (0x86 -> †)
    assert reverse_cp437_mojibake("L”ner till tj„nstem„n (avgiftsbefriade)") == "Löner till tjänstemän (avgiftsbefriade)"

  def test_returns_none_on_clean_names_and_on_bytes_it_cannot_safely_map(self) -> None:
    assert reverse_cp437_mojibake("Kassa") is None
    assert reverse_cp437_mojibake("Företagskonto") is None  # ö (0xF6) is not a CP437 letter byte

  def test_recovers_the_gateway_migration_strings(self) -> None:
    # The retired gateway decoded CP437 SIE bytes as windows-1252 before JSON-encoding them: ö 0x94 -> U+201D ”,
    # ä 0x84 -> U+201E „, Ä 0x8E -> U+017D Ž. All four reported strings reverse losslessly.
    assert reverse_cp437_mojibake("Ink”p tj„nster inom EU") == "Inköp tjänster inom EU"
    assert reverse_cp437_mojibake("L”neutbetalning") == "Löneutbetalning"
    assert reverse_cp437_mojibake("BANKTJŽNSTER") == "BANKTJÄNSTER"
    assert reverse_cp437_mojibake("UTLŽGG") == "UTLÄGG"

  def test_never_routes_space_padded_typography_into_the_cp437_reversal(self) -> None:
    assert has_cp1252_artifact("Betalning enligt avtal ” 2024") is False
    assert resolve_correct_name("Betalning enligt avtal ” 2024", []) is None
    assert has_cp1252_artifact("Avvaktar underlag …") is False
    assert resolve_correct_name("Avvaktar underlag …", []) is None


class TestResolveCorrectNameCp437Branch:
  def test_reverses_a_cp437_as_cp1252_name_without_a_sibling(self) -> None:
    assert resolve_correct_name("™vriga fastighetskostnader", []) == RepairResult("Övriga fastighetskostnader", "reverse_cp437")


class TestSignatureDetectors:
  def test_detects_lost_byte_and_mojibake(self) -> None:
    assert has_lost_byte("Ackumulerade nedskrivningar p" + REPLACEMENT_CHAR + " bilar") is True
    assert has_lost_byte("Kassa") is False
    assert has_mojibake_signature("FÃ¶retagskonto") is True
    assert has_mojibake_signature("Företagskonto") is False


class TestResolveCorrectName:
  def test_restores_a_stripped_name_from_a_diacritic_bearing_sibling(self) -> None:
    r = resolve_correct_name(
      "Utgaende moms forsaljning inom Sverige, 25%",
      [
        "Utgående moms försäljning inom Sverige, 25%",  # seed wording (clean sibling)
        "Utgående moms på försäljning inom Sverige, 25 %",  # BAS wording (different, won't match)
      ],
    )
    assert r == RepairResult("Utgående moms försäljning inom Sverige, 25%", "sibling_stripped")

  def test_restores_a_lost_byte_name_by_wildcard_matching_one_sibling(self) -> None:
    r = resolve_correct_name(
      f"Ackumulerade nedskrivningar p{REPLACEMENT_CHAR} bilar",
      ["Ackumulerade nedskrivningar på bilar", "Ackumulerade avskrivningar på bilar"],
    )
    assert r == RepairResult("Ackumulerade nedskrivningar på bilar", "sibling_lostbyte")

  def test_reverses_a_double_encoded_name_without_needing_a_sibling(self) -> None:
    assert resolve_correct_name("Ã…rets resultat", []) == RepairResult("Årets resultat", "reverse")

  def test_leaves_a_clean_name_untouched(self) -> None:
    assert resolve_correct_name("Företagskonto", ["Företagskonto"]) is None
    assert resolve_correct_name("Kassa", []) is None

  def test_refuses_to_guess_when_a_stripped_name_has_no_diacritic_bearing_sibling(self) -> None:
    assert resolve_correct_name("Forsaljning webshop", ["Forsaljning webshop"]) is None

  def test_refuses_to_guess_a_lost_byte_name_when_two_distinct_siblings_match(self) -> None:
    # 'Utgaende' (no diacritic) also matches the wildcard -> ambiguous -> None.
    assert resolve_correct_name(f"Utg{REPLACEMENT_CHAR}ende", ["Utgående", "Utgaende"]) is None

  def test_ignores_corrupt_candidates_when_choosing_a_canonical(self) -> None:
    r = resolve_correct_name("Leverantorsskulder", ["LeverantÃ¶rsskulder", "Leverantörsskulder"])
    assert r is not None
    assert r.corrected == "Leverantörsskulder"

  def test_never_strips_a_correct_name_down_to_a_de_accented_sibling(self) -> None:
    assert resolve_correct_name("Försäljning varor 25%", ["Försaljning varor 25%"]) is None
    assert resolve_correct_name("Ränteintäkter", ["Ränteintakter"]) is None

  def test_does_not_pick_a_cp437_as_cp1252_sibling_for_a_lost_byte_name(self) -> None:
    r = resolve_correct_name(f"F{REPLACEMENT_CHAR}rmedlad frakt", ["F”rmedlad frakt", "Förmedlad frakt"])
    assert r == RepairResult("Förmedlad frakt", "sibling_lostbyte")

  def test_classifies_cp1252_artifacts_as_not_clean(self) -> None:
    assert has_cp1252_artifact("F”rmedlad frakt") is True
    assert has_cp1252_artifact("™vriga fastighetskostnader") is True  # Ö -> ™ at word start
    assert has_cp1252_artifact("Förmedlad frakt") is False
    assert is_clean("Förmedlad frakt") is True
    assert is_clean("F”rmedlad frakt") is False
    assert is_clean(f"F{REPLACEMENT_CHAR}rmedlad") is False
    assert is_clean("FÃ¶retagskonto") is False

  def test_does_not_flag_a_legitimate_space_padded_en_dash_as_corrupt(self) -> None:
    assert has_cp1252_artifact("Kundfordringar – delad faktura") is False
    assert has_cp1252_artifact("Periodiseringsfond 2021 – nr 2") is False
    assert is_clean("Kundfordringar – delad faktura") is True
    assert resolve_correct_name(f"Kundfordringar {REPLACEMENT_CHAR} delad faktura", ["Kundfordringar – delad faktura"]) == RepairResult(
      "Kundfordringar – delad faktura", "sibling_lostbyte"
    )
