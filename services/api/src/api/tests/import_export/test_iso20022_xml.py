"""Reading ISO 20022 XML (port of src/lib/import/shared/__tests__/iso20022-xml.test.ts)."""

from api.sie.shared.iso20022_xml import extract_all_text, extract_amount, extract_text_content, plain_xml


class TestPlainXml:
  def test_drops_comments_and_leaves_everything_else_as_written(self) -> None:
    assert plain_xml("<a><!-- one --><b>1</b><!-- two\nlines --></a>") == "<a><b>1</b></a>"
    assert plain_xml("<a><b>1 &amp; 2</b></a>") == "<a><b>1 &amp; 2</b></a>"

  def test_turns_a_cdata_section_into_the_escaped_text_it_stands_for(self) -> None:
    xml = plain_xml("<Ustrd><![CDATA[Faktura <1004> & mer]]></Ustrd>")
    assert xml == "<Ustrd>Faktura &lt;1004&gt; &amp; mer</Ustrd>"
    assert extract_text_content(xml, "Ustrd") == "Faktura <1004> & mer"

  def test_reads_either_opener_inside_the_other_as_part_of_it(self) -> None:
    cdata_first = plain_xml("<a><b><![CDATA[x <!-- y]]></b><c>kept</c><!-- real --></a>")
    assert extract_all_text(cdata_first, "b") == ["x <!-- y"]
    assert extract_text_content(cdata_first, "c") == "kept"
    assert plain_xml("<a><!-- <![CDATA[ --><b>kept</b><c><![CDATA[1 < 2]]></c></a>") == "<a><b>kept</b><c>1 &lt; 2</c></a>"

  def test_leaves_a_section_that_never_closes_as_it_is_written(self) -> None:
    assert plain_xml("<a><b>1</b><!-- open") == "<a><b>1</b><!-- open"
    assert plain_xml("<a><!-- done --><![CDATA[open") == "<a><![CDATA[open"
    assert plain_xml("<!-- open <![CDATA[x]]>") == "<!-- open <![CDATA[x]]>"


class TestExtractAmount:
  def test_reads_the_amount_and_its_currency_however_the_attribute_is_spaced_or_quoted(self) -> None:
    assert extract_amount('<Amt Ccy="SEK">1234.56</Amt>') == {"value": "1234.56", "currency": "SEK"}
    assert extract_amount("<Amt  Ccy = 'usd' >10</Amt>") == {"value": "10", "currency": "USD"}
    assert extract_amount("<Amt>10</Amt>") == {"value": "10", "currency": None}

  def test_matches_the_element_name_exactly(self) -> None:
    xml = '<RfrdDocAmt><RmtdAmt Ccy="SEK">5.00</RmtdAmt></RfrdDocAmt><Amt Ccy="SEK">7.00</Amt>'
    assert extract_amount(xml) == {"value": "7.00", "currency": "SEK"}
    assert extract_amount(xml, "RmtdAmt") == {"value": "5.00", "currency": "SEK"}
    assert extract_amount(xml, "CdtNoteAmt") is None
