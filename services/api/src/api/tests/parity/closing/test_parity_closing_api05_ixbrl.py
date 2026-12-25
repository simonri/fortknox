"""Golden parity of the iXBRL documents (recorded by docs/port/tools/parity/record_closing_api05_ixbrl.py): whole K2 and K3 documents
byte for byte, the pages markup prints on, the text helpers, the K3 seams and the layout of the kassaflödesanalys."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from api.annual_report.ixbrl.certificate_role import certificate_role
from api.annual_report.ixbrl.document.generate import generate_ixbrl_document
from api.annual_report.ixbrl.document.layout import embed_kontrollsumma
from api.annual_report.ixbrl.document.print_model import measure_markup, page_height, paginate, print_block
from api.annual_report.ixbrl.document.xml import escape_attr, escape_text, format_percent_abs, format_sek_abs, paragraph_list
from api.annual_report.ixbrl.k2_mapper import ConceptAmount
from api.annual_report.ixbrl.k3_adapters import k3_cash_flow_input, k3_concept_amounts, k3_equity_input
from api.reports.kassaflodesanalys_layout import KASSAFLODESANALYS_LAYOUT

type Row = dict[str, Any]


def test_the_k2_documents(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  assert_parity(generate_ixbrl_document, parity_fixture("closing/ixbrl_k2_documents.expected.json.gz"))


def test_the_k3_documents(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  assert_parity(generate_ixbrl_document, parity_fixture("closing/ixbrl_k3_documents.expected.json.gz"))


def test_the_pages_markup_prints_on(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  def pages(markups: list[str]) -> Row:
    blocks = [print_block(markup) for markup in markups]
    return {
      "boxes": [[[Decimal(str(length)) for length in box] for box in measure_markup(markup)] for markup in markups],
      "height": Decimal(str(page_height(blocks))),
      "pages": [list(page) for page in paginate(blocks)],
    }

  assert_parity(pages, parity_fixture("closing/ixbrl_pages.expected.json.gz"))


def test_the_text_helpers(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  def helpers(text: str, amount: Any) -> Row:
    return {
      "text": escape_text(text),
      "attr": escape_attr(text),
      "paragraphs": paragraph_list(text),
      "role": certificate_role(text),
      "sek": format_sek_abs(amount),
      "percent": format_percent_abs(amount),
      "checksummed": embed_kontrollsumma("<head></head><p></head></p>", "abc=", "SHA-256"),
    }

  assert_parity(helpers, parity_fixture("closing/ixbrl_helpers.expected.json.gz"))


def test_the_k3_seams(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  def seams(report: Row, br: Row, framework: Any) -> Row:
    amounts = {concept: ConceptAmount(amount["current"], amount["previous"]) for concept, amount in br.items()}
    renamed_rr, renamed_br = k3_concept_amounts(amounts, amounts)
    return {
      "rr": {concept: {"current": amount.current, "previous": amount.previous} for concept, amount in renamed_rr.items()},
      "br": {concept: {"current": amount.current, "previous": amount.previous} for concept, amount in renamed_br.items()},
      "equity": k3_equity_input(report, amounts, framework),
      "cash_flow": k3_cash_flow_input(report),
    }

  assert_parity(seams, parity_fixture("closing/ixbrl_k3_seams.expected.json.gz"), signed_zero=False)


def test_the_layout_of_the_kassaflodesanalys(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  def layout() -> list[list[Any]]:
    return [[row.key, row.section, row.kind, row.label, row.concept, row.always_show] for row in KASSAFLODESANALYS_LAYOUT]

  assert_parity(layout, parity_fixture("closing/kassaflodesanalys_layout.expected.json.gz"))
