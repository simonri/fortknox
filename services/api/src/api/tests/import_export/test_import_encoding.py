"""Port of src/lib/import/shared/__tests__/encoding.test.ts. The garbled literals are the subject under test and must stay
byte-exact."""

import pytest
from api.sie.shared.encoding import decode_file_content, decode_string_content, has_encoding_issues, prepare_content, strip_bom


class TestDecodeString:
  @pytest.mark.parametrize(
    ("garbled", "text"),
    [
      ("MalmÃ¶", "Malmö"),
      ("Ã¥re", "åre"),
      ("LinkÃ¶ping", "Linköping"),
      ("G\u00c3\u0096TEBORG", "GÖTEBORG"),
      ("HISINGS K\u00c3\u0084RRA", "HISINGS KÄRRA"),
      ("\u00c3\u0085NGE", "ÅNGE"),
    ],
  )
  def test_reads_utf8_that_was_read_as_latin_1(self, garbled: str, text: str) -> None:
    assert decode_string_content(garbled) == text

  @pytest.mark.parametrize(
    ("garbled", "text"),
    [
      ("G\u00c3\u2013TEBORG", "GÖTEBORG"),
      ("HISINGS K\u00c3\u201eRRA", "HISINGS KÄRRA"),
      ("\u00c3\u2026NGE", "ÅNGE"),
      ("\u00c3\u2026rets resultat f\u00c3\u00b6r \u00c3\u2013vriga", "Årets resultat för Övriga"),
    ],
  )
  def test_reads_utf8_that_was_read_as_windows_1252(self, garbled: str, text: str) -> None:
    assert decode_string_content(garbled) == text

  @pytest.mark.parametrize("text", ["Malmö Malm\u00c3\u00b6", "Foo\ufffdbar"])
  def test_never_half_repairs_what_is_not_one_clean_double_encoding(self, text: str) -> None:
    assert decode_string_content(text) == text

  @pytest.mark.parametrize("text", ["GÖTEBORG", "Malmö", "STOCKHOLM", "", "Café", "München", "123 Main St"])
  def test_leaves_correct_text_alone(self, text: str) -> None:
    assert decode_string_content(text) == text

  def test_a_second_run_changes_nothing(self) -> None:
    once = decode_string_content("MalmÃ¶")
    assert decode_string_content(once) == once == "Malmö"


class TestHasEncodingIssues:
  @pytest.mark.parametrize("text", ["Foo\ufffdbar", "MalmÃ¶", "Ã¥re", "Ã¤lg", "G\u00c3\u0096TEBORG", "\u00c3\u0085NGE", "\u00c3\u0084RRA"])
  def test_finds_replacement_characters_and_the_six_swedish_letters(self, text: str) -> None:
    assert has_encoding_issues(text)

  @pytest.mark.parametrize("text", ["Stockholm", "Malmö", "Café"])
  def test_passes_clean_text(self, text: str) -> None:
    assert not has_encoding_issues(text)


@pytest.mark.parametrize(
  ("data", "text"),
  [
    pytest.param("GÖTEBORG".encode(), "GÖTEBORG", id="utf-8"),
    pytest.param(b"G\xd6TEBORG", "GÖTEBORG", id="windows-1252"),
    pytest.param(b"\xef\xbb\xbf" + "Bokföringsdag;Belopp".encode(), "Bokföringsdag;Belopp", id="utf-8 with a mark"),
    # The mark's bytes never enter the Windows-1252 reading.
    pytest.param(b"\xef\xbb\xbfDatum;\xd6", "Datum;Ö", id="windows-1252 behind a utf-8 mark"),
    pytest.param(b"\xef\xbb\xbf\xef\xbb\xbfx", "x", id="two utf-8 marks"),
    pytest.param(b"\xff\xfe\xd6\x00r\x00e\x00", "Öre", id="utf-16 le"),
    pytest.param(b"\xfe\xff\x00\xd6\x00r\x00e", "Öre", id="utf-16 be"),
  ],
)
def test_decodes_a_file(data: bytes, text: str) -> None:
  assert decode_file_content(data) == text


@pytest.mark.parametrize(
  ("content", "stripped"),
  [
    ("\ufeffDatum;Belopp", "Datum;Belopp"),
    ("ï»¿Datum;Belopp", "Datum;Belopp"),
    ("Datum;Belopp", "Datum;Belopp"),
    ("Datum;ï»¿Belopp", "Datum;ï»¿Belopp"),
  ],
)
def test_strips_only_a_leading_mark(content: str, stripped: str) -> None:
  assert strip_bom(content) == stripped


class TestPrepareContent:
  """Excel writes `sep=;` as line 1. The format detectors read the first line, so a bank export saved through Excel matched
  no format at all while the hint was left in place."""

  @pytest.mark.parametrize(
    ("content", "first_line"),
    [
      ("sep=;\r\nBokföringsdag;Belopp\r\n2026-01-15;-99,00", "Bokföringsdag;Belopp"),
      ('"sep=,"\nDatum,Belopp', "Datum,Belopp"),
      ("\ufeffsep=;\nDatum;Belopp", "Datum;Belopp"),
      # A data row that merely starts the same way.
      ("sep=1;2;3\nDatum;Belopp", "sep=1;2;3"),
    ],
  )
  def test_drops_the_separator_hint(self, content: str, first_line: str) -> None:
    assert prepare_content(content).split("\n")[0] == first_line

  def test_survives_a_file_that_is_nothing_but_the_hint(self) -> None:
    assert prepare_content("sep=;") == ""

  def test_repairs_the_text_and_its_line_endings(self) -> None:
    assert prepare_content("Datum;MalmÃ¶\r\nA;B\rC;D") == "Datum;Malmö\nA;B\nC;D"
