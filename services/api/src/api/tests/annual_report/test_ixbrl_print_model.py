"""The print model (src/lib/bokslut/ixbrl/__tests__/print-model.test.ts): what a piece of the document takes of a sheet in Bolagsverket's
PDF converter, and how a long section is divided into pages. The expected figures are positions read off the PDFs the testbänk made of a
test company's document on 2026-11-24."""

import math
from collections.abc import Iterable, Sequence

import pytest
from api.annual_report.ixbrl.document.layout import CSS
from api.annual_report.ixbrl.document.print_model import SHEET_HEIGHT, PrintBlock, PrintBox, PrintPage, measure_markup, page_height, paginate, print_block
from api.annual_report.ixbrl.document.xml import el

# The width of a whole line, where a page is filled to a careful one.
FULL_WIDTH = 478.3
PRINCIPLES = (
  "Årsredovisningen är upprättad i enlighet med Årsredovisningslagen och Bokföringsnämndens allmänna råd BFNAR 2016:10 Årsredovisning i "
  + "mindre företag (K2)."
)
SHARE_CAPITAL = "Aktiekapital: 125 000 kr. Antal aktier: 1 250. Kvotvärde per aktie: 100 kr."


def points(expected: float) -> object:
  return pytest.approx(expected, abs=0.005)


def row(label: str, amount: str, cls: str | None = None) -> str:
  return el("tr", {"class": cls}, el("th", {"scope": "row"}, label) + el("td", {"class": "num"}, amount))


def table(rows: Iterable[str]) -> str:
  return el("table", {}, "".join(rows))


def total(boxes: Iterable[PrintBox]) -> float:
  return sum(box.height for box in boxes)


def paragraph_height(text: str) -> float:
  return measure_markup(el("p", {}, text))[0].height


def printed_lines(text: str) -> int:
  return round(paragraph_height(text) / 16.2)


@pytest.mark.parametrize(
  "rule",
  [
    ".ar-page { padding: 2em 2.5em; margin: 1em 0; border: 1px solid #eee; page-break-after: always; }",
    ".ar-page-hdr { font-size: 80%; color: #333; border-bottom: 1px solid #999; margin-bottom: 1.5em; padding-bottom: 0.25em; overflow: hidden; }",
    "body { font-family: 'Times New Roman', Times, serif; margin: 0 auto; max-width: 46em; color: #000; }",
    "h2 { font-size: 125%; margin: 1.5em 0 0.5em; }",
    "h3 { font-size: 105%; margin: 1.2em 0 0.4em; }",
    "h4 { font-size: 100%; font-style: italic; font-weight: normal; margin: 1em 0 0.3em; }",
    "p { margin: 0 0 0.8em; line-height: 1.35; }",
    "table { width: 100%; border-collapse: collapse; margin: 0 0 1.2em; }",
    "th, td { text-align: left; vertical-align: bottom; padding: 0.15em 0.4em 0.15em 0; font-size: 95%; }",
    "tr { page-break-inside: avoid; }",
    "th.num, td.num { text-align: right; white-space: nowrap; }",
    "tr.subtotal th, tr.subtotal td { border-top: 1px solid #000; font-weight: bold; }",
    "tr.total th, tr.total td { border-top: 1px solid #000; border-bottom: 3px double #000; font-weight: bold; }",
    "tr.section th { font-weight: bold; padding-top: 0.8em; }",
    ".ar-page-hdr .ar-page-id { float: left; }",
    ".ar-page-hdr .ar-page-no { float: right; }",
    "@media print { .ar-page { border: none; margin: 0; padding-bottom: 0; } }",
  ],
)
def test_the_style_sheet_the_model_is_measured_against(rule: str) -> None:
  """The heights below are these rules in points. A change here without the same change in print_model.py moves every page break in the
  PDF."""
  assert rule in CSS.splitlines()


class TestMeasureMarkup:
  def test_measures_a_heading_a_paragraph_and_a_table_as_the_converter_prints_them(self) -> None:
    markup = [el("h3", {"id": "not-1"}, "Not 1 Aktiekapital"), el("p", {}, "Aktiekapital: 25 000 kr."), table([row("Inköp", "150 000")])]
    heading, paragraph, rows = measure_markup("\n".join(markup))
    # h3: 12.6 pt type on one line, 1.2em above and 0.4em below.
    assert heading == (points(15.12), points(14.48), points(5.04))
    # p: one line of 1.35 x 12 pt and 0.8em below.
    assert paragraph == (0, points(16.2), points(9.6))
    # A table row measured 16.55 pt from row to row in the PDF.
    assert (rows.height, rows.bottom) == (points(16.52), points(14.4))

  def test_adds_the_rule_over_a_sum_row_and_the_double_rule_under_a_total(self) -> None:
    plain = total(measure_markup(table([row("Inköp", "1")])))
    assert total(measure_markup(table([row("Utgående", "1", "subtotal")]))) - plain == points(0.75)
    assert total(measure_markup(table([row("Redovisat värde", "1", "total")]))) - plain == points(3)

  def test_sees_through_a_fact_that_holds_paragraphs(self) -> None:
    fact = el("ix:nonNumeric", {"contextRef": "period0", "name": "se-gen-base:X"}, el("p", {}, "Ett.") + "\n" + el("p", {}, "Två."))
    assert len(measure_markup(fact)) == 2

  def test_counts_text_outside_any_block_as_lines_of_its_own_and_tuple_declarations_as_nothing(self) -> None:
    declarations = '<ix:tuple name="se-gaap-ext:T" tupleID="T1"/><ix:tuple name="se-gaap-ext:T" tupleID="T2"/>'
    assert len(measure_markup(declarations + table([row("Maskiner", "5 år")]))) == 1
    (bare,) = measure_markup(el("ix:nonNumeric", {"contextRef": "balans0", "name": "se-gen-base:Y"}, "Inga."))
    assert bare.height == points(13.79)

  def test_counts_a_forced_line_break_and_an_empty_line_as_lines(self) -> None:
    assert paragraph_height("Ett<br/>Två<br/><br/>Fyra") == points(4 * 16.2)

  def test_counts_the_lines_the_converter_printed(self) -> None:
    # In the PDF the first line of the principles note ended after "Bokföringsnämndens" (88 letters) and the rest took a second line.
    assert paragraph_height(PRINCIPLES) == points(2 * 16.2)
    assert paragraph_height(SHARE_CAPITAL) == points(16.2)

  def test_wraps_capitals_sooner_than_small_letters_and_counts_the_lines_of_a_word_wider_than_the_page(self) -> None:
    small = "bolaget tillämpar samma principer som föregående år " * 4
    assert printed_lines(small.upper()) > printed_lines(small)
    assert printed_lines("M" * 120) == 3

  def test_reads_an_escaped_character_as_one_and_a_letter_written_with_a_combining_mark_as_the_letter(self) -> None:
    assert printed_lines("&amp;" * 60) == printed_lines("&" * 60)
    assert printed_lines("a\u030a" * 100) == printed_lines("å" * 100)

  def test_counts_fewer_or_as_many_lines_at_the_full_width_as_at_the_careful_one(self) -> None:
    prose = el("p", {}, "Bolaget tillämpar samma redovisningsprinciper som föregående räkenskapsår om inte annat anges. " * 40)
    careful, likely = measure_markup(prose)[0].height, measure_markup(prose, FULL_WIDTH)[0].height
    assert careful * 0.8 < likely <= careful

  def test_wraps_a_row_label_in_what_the_figure_columns_leave(self) -> None:
    label = "Återförda nedskrivningar på försäljningar respektive utrangeringar av maskiner och andra tekniska anläggningar"
    one = total(measure_markup(table([row("Inköp", "150 000")])))
    assert total(measure_markup(table([row(label, "150 000")]))) > one * 1.5


def test_the_height_of_the_notes_page_the_converter_fitted_on_one_sheet_is_as_it_printed_it() -> None:
  # Not 1 to 4 of the test company: on the sheet the last row's text ended 785.1 pt down, of which 28.35 pt are the converter's margin
  # and the rest of the row's box about 4 pt.
  rows = [
    row("", "2025-12-31"),
    *[row("Inköp", "150 000")] * 7,
    row("Utgående anskaffningsvärden", "828 000", "subtotal"),
    *[row("Fusion", "−48 000")] * 6,
    row("Utgående avskrivningar", "−190 382", "subtotal"),
    *[row("Fusion", "−11 000")] * 7,
    row("Utgående nedskrivningar", "−66 000", "subtotal"),
    row("Redovisat värde", "571 618", "total"),
  ]
  page = [
    el("h2", {}, "Noter"),
    el("h3", {}, "Not 1 Redovisnings- och värderingsprinciper"),
    el("p", {}, PRINCIPLES),
    el("h3", {}, "Not 2 Aktiekapital"),
    el("p", {}, SHARE_CAPITAL),
    el("h3", {}, "Not 3 Avskrivningar"),
    el("p", {}, "Avskrivningar görs linjärt över bedömd nyttjandeperiod:"),
    table([el("tr", {}, el("td", {}, "Maskiner") + el("td", {"class": "num"}, "3-10 år"))]),
    el("h3", {}, "Not 4 Anläggningstillgångar"),
    el("h4", {}, "Maskiner och andra tekniska anläggningar"),
    table(rows),
  ]
  height = page_height([print_block("\n".join(page))])
  assert 785.1 < 28.35 + height < 785.1 + 6
  assert height < SHEET_HEIGHT


def lines(count: int) -> PrintBlock:
  return print_block(el("p", {}, "<br/>".join(f"Rad {number}" for number in range(1, count + 1))))


def sheets_of(pages: Sequence[PrintPage]) -> list[int]:
  return [page.sheets for page in pages]


class TestPaginate:
  def test_keeps_everything_on_one_page_while_it_fits_a_sheet(self) -> None:
    blocks = [lines(10)] * 3
    assert paginate(blocks) == [PrintPage("\n".join(block.html for block in blocks), 1)]

  def test_closes_a_page_before_the_block_that_would_pass_the_foot_of_the_sheet(self) -> None:
    # A sheet holds 785 pt; the header and the page's padding take 64 pt and a block of 20 lines 324 pt and its margin.
    pages = paginate([lines(20)] * 5)
    assert [page.html.count("</p>") for page in pages] == [2, 2, 1]
    assert sheets_of(pages) == [1, 1, 1]
    for page in pages:
      assert page_height([print_block(page.html)]) <= SHEET_HEIGHT - 16

  def test_never_divides_a_block_one_taller_than_a_sheet_gets_its_own_page_and_counts_its_sheets(self) -> None:
    # 150 forced lines printed on four sheets in the converter.
    pages = paginate([lines(5), lines(150), lines(5)])
    assert sheets_of(pages) == [1, 4, 1]
    assert pages[1].html == lines(150).html

  def test_counts_the_sheets_of_a_tall_block_from_its_likeliest_height_not_from_the_careful_one(self) -> None:
    # A text whose careful height passes the foot of a sheet that its lines at full width do not reach: the count is the likelier, lower
    # one.
    sentence = "Bolaget tillämpar samma redovisningsprinciper som föregående räkenskapsår om inte annat anges i noten. "

    def sheets_at(height: float) -> int:
      return math.ceil((24 + 25.21 + 14.4 + height) / SHEET_HEIGHT)

    texts = (el("p", {}, sentence * repeats) for repeats in range(60, 400))
    counted = ((html, *(sheets_at(measure_markup(html, *width)[0].height) for width in ((), (FULL_WIDTH,)))) for html in texts)
    html, _, likely = next(each for each in counted if each[1] > each[2])
    assert paginate([print_block(html)]) == [PrintPage(html, likely)]

  def test_counts_one_sheet_for_a_single_block_that_reaches_the_last_16_pt_of_the_sheet(self) -> None:
    # 44 lines alone on a page end 9 pt above the foot; the converter printed them on one sheet and dropped the margin under the
    # paragraph.
    assert paginate([lines(44)]) == [PrintPage(lines(44).html, 1)]

  def test_gives_no_page_for_no_blocks(self) -> None:
    assert paginate([]) == []
