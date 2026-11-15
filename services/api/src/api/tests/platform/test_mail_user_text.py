"""Port of src/lib/email/__tests__/user-text.test.ts."""

from api.mailer.user_text import apply_placeholders, escape_html, sanitize_subject_line, user_text_to_html


class TestEscapeHtml:
  def test_escapes_all_five_special_characters(self) -> None:
    assert escape_html("&<>\"'") == "&amp;&lt;&gt;&quot;&#39;"

  def test_leaves_normal_text_untouched(self) -> None:
    assert escape_html("Hej Erik, här är fakturan.") == "Hej Erik, här är fakturan."


class TestUserTextToHtml:
  def test_escapes_before_converting_newlines_so_user_typed_br_stays_escaped(self) -> None:
    assert user_text_to_html("a<br>b\nc") == "a&lt;br&gt;b<br>c"

  def test_converts_crlf_cr_and_lf_to_br(self) -> None:
    assert user_text_to_html("a\r\nb\rc\nd") == "a<br>b<br>c<br>d"


class TestSanitizeSubjectLine:
  def test_flattens_newlines_to_spaces_and_trims(self) -> None:
    assert sanitize_subject_line(" Faktura\r\n1042\n ") == "Faktura 1042"

  def test_leaves_a_normal_subject_untouched(self) -> None:
    assert sanitize_subject_line("Faktura 1042 från Acme AB") == "Faktura 1042 från Acme AB"


class TestApplyPlaceholders:
  values = {"fakturanummer": "1042", "förnamn": "Erik"}

  def test_substitutes_known_keys(self) -> None:
    assert apply_placeholders("Faktura {fakturanummer} till {förnamn}", self.values) == "Faktura 1042 till Erik"

  def test_leaves_unknown_keys_literal(self) -> None:
    assert apply_placeholders("{fakturanumer}", self.values) == "{fakturanumer}"

  def test_is_forgiving_about_case_and_inner_whitespace(self) -> None:
    assert apply_placeholders("{ Förnamn }", self.values) == "Erik"

  def test_leaves_empty_braces_literal(self) -> None:
    assert apply_placeholders("a {} b", self.values) == "a {} b"

  def test_does_not_re_substitute_values_single_pass(self) -> None:
    assert apply_placeholders("{namn}", {"namn": "{fakturanummer}"}) == "{fakturanummer}"
