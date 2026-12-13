"""Port of lib/bookkeeping/__tests__/charset-repair.test.ts (7 cases)."""

from api.bookkeeping.charset_repair import has_cp1252_artifact, has_mojibake_signature, reverse_mojibake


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


class TestSignatureDetectors:
  def test_detects_the_double_encoded_signature(self) -> None:
    assert has_mojibake_signature("FÃ¶retagskonto") is True
    assert has_mojibake_signature("Företagskonto") is False

  def test_detects_a_letter_adjacent_cp1252_artifact(self) -> None:
    assert has_cp1252_artifact("F”rmedlad frakt") is True
    assert has_cp1252_artifact("™vriga fastighetskostnader") is True  # Ö -> ™ at word start
    assert has_cp1252_artifact("Förmedlad frakt") is False

  def test_does_not_flag_legitimate_space_padded_typography(self) -> None:
    # A curly quote, ellipsis or en-dash that is NOT letter-adjacent is
    # punctuation, not a mangled diacritic. Real BAS names carry the en-dash:
    # "Kundfordringar - delad faktura" (1513), "Periodiseringsfond 2021 - nr 2".
    assert has_cp1252_artifact("Betalning enligt avtal ” 2024") is False
    assert has_cp1252_artifact("Avvaktar underlag …") is False
    assert has_cp1252_artifact("Kundfordringar – delad faktura") is False
    assert has_cp1252_artifact("Periodiseringsfond 2021 – nr 2") is False
