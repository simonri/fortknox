"""Golden parity of the årsredovisning PDFs and the depreciation figures of the note on anläggningstillgångar (recorded by
docs/port/tools/parity/record_closing_api01_pdf.py)."""

from collections.abc import Callable, Iterable
from dataclasses import asdict
from typing import Any

import pypdfium2
from api.annual_report.arsredovisning_k3_pdf import arsredovisning_k3_document
from api.annual_report.arsredovisning_pdf import arsredovisning_document
from api.annual_report.asset_note_figures import PeriodLike, PostedScheduleRow, TransitionSplitOpening, compute_asset_note_figures
from api.annual_report.ixbrl.revisorspateckning import build_revisorspateckning, pateckning_mening, version_pateckning_facts
from api.annual_report.ixbrl.whole_kronor import round_thousands
from api.annual_report.pdf_document import ArsredovisningDocument, Block, Group, Text, render_arsredovisning_html
from api.annual_report.signature_pages import signature_date
from api.closing.component_depreciation import compute_component_depreciation
from api.closing.depreciation_engine import AnnualDepreciation, PostedDepreciationPeriod, compute_annual_depreciation
from api.common.pdf.render import html_to_pdf
from api.tests.parity.conftest import ParityFixture

type Load = Callable[[str], ParityFixture]
type Check = Callable[..., None]
type Row = dict[str, Any]


def _texts(blocks: Iterable[Block]) -> list[str]:
  texts: list[str] = []
  for block in blocks:
    if isinstance(block, Text):
      texts.append(block.text)
    elif isinstance(block, Group):
      texts += _texts(block.blocks)
    else:
      texts += [cell.text for cell in block.cells]
  return texts


def _document(props: Row) -> ArsredovisningDocument:
  build = arsredovisning_k3_document if props["data"]["accounting_framework"] == "k3" else arsredovisning_document
  return build(**{"report_data": props["data"]} | {key: props[key] for key in ("mode",) if key in props})


def _page_count(document: ArsredovisningDocument) -> int:
  return len(pypdfium2.PdfDocument(html_to_pdf(render_arsredovisning_html(document))))


def test_arsredovisning_prints_the_same_texts(parity_fixture: Load) -> None:
  for index, case in enumerate(parity_fixture("closing/arsredovisning_pdf.expected.json.gz").cases):
    document = _document(case.args[0])
    printed = [
      {
        "header": [document.header_left, document.header_right],
        "label": section.label,
        "watermark": document.watermark == "GRANSKNINGSUTKAST",
        "texts": _texts(section.blocks),
      }
      for section in document.sections
    ]
    assert printed == case.result["pages"], f"case {index}"


def test_arsredovisning_breaks_on_the_same_number_of_pages(parity_fixture: Load) -> None:
  cases = parity_fixture("closing/arsredovisning_pdf.expected.json.gz").cases[:40]
  differing = [(i, got, case.result["pageCount"]) for i, case in enumerate(cases) if (got := _page_count(_document(case.args[0]))) != case.result["pageCount"]]
  # A note taller than a page: react-pdf leaves the heading "Noter" alone and starts it on a page of its own.
  assert differing == [(18, 10, 11), (28, 10, 11)]


def test_compute_asset_note_figures(parity_fixture: Load, assert_parity: Check) -> None:
  def figures(params: Row) -> Row:
    found = compute_asset_note_figures(
      assets=params["assets"],
      posted_schedules=[PostedScheduleRow(**row) for row in params["postedSchedules"]],
      fiscal_periods=[PeriodLike(**row) for row in params["fiscalPeriods"]],
      current_period_id=params["currentPeriodId"],
      transition_splits=[TransitionSplitOpening(**row) for row in params["transitionSplits"]],
    )
    return {key: {"ibAck": row.ib_ack, "aretsAvskrivning": row.arets_avskrivning, "avgaendeAck": row.avgaende_ack} for key, row in found.items()}

  assert_parity(figures, parity_fixture("closing/asset_note_figures.expected.json.gz"))


def test_compute_annual_depreciation(parity_fixture: Load, assert_parity: Check) -> None:
  def annual(asset: Row, period: Row, prior: Any) -> Row:
    history = [PostedDepreciationPeriod(**row) for row in prior] if isinstance(prior, list) else prior
    charge: AnnualDepreciation = compute_annual_depreciation(asset, period, history)
    return {"amount": charge.amount, "proRated": charge.pro_rated}

  assert_parity(annual, parity_fixture("closing/annual_depreciation.expected.json.gz"))


def test_compute_component_depreciation(parity_fixture: Load, assert_parity: Check) -> None:
  def components(asset: Row, period: Row) -> Row:
    result = compute_component_depreciation(asset, period)
    charges = [
      {
        "componentId": charge.component_id,
        "name": charge.name,
        "amount": charge.amount,
        "openingAmount": charge.opening_amount,
        "openingDate": charge.opening_date,
        "registered": charge.registered,
      }
      for charge in result.per_component
    ]
    return {"amount": result.amount, "proRated": result.pro_rated, "perComponent": charges}

  assert_parity(components, parity_fixture("closing/component_depreciation.expected.json.gz"))


def test_signature_date(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(signature_date, parity_fixture("closing/signature_date.expected.json.gz"))


def test_round_thousands(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(round_thousands, parity_fixture("closing/round_thousands.expected.json.gz"))


def test_pateckning_mening(parity_fixture: Load, assert_parity: Check) -> None:
  assert_parity(pateckning_mening, parity_fixture("closing/pateckning_mening.expected.json.gz"))


def test_version_pateckning_facts(parity_fixture: Load, assert_parity: Check) -> None:
  def facts(rows: list[Row], profile: Row | None) -> Row | None:
    found = version_pateckning_facts(rows, profile)
    return {"firmName": found.firm_name, "opinion": found.opinion} if found else None

  assert_parity(facts, parity_fixture("closing/version_pateckning_facts.expected.json.gz"))


def test_build_revisorspateckning(parity_fixture: Load, assert_parity: Check) -> None:
  names = {"first_name": "firstName", "last_name": "lastName", "signed_date": "signedDate"}

  def pateckning(rows: list[Row], profile: Row) -> Row | None:
    found = build_revisorspateckning(rows, profile)
    if found is None:
      return None
    return asdict(found) | {"revisorer": [{names.get(key, key): value for key, value in asdict(revisor).items()} for revisor in found.revisorer]}

  assert_parity(pateckning, parity_fixture("closing/build_revisorspateckning.expected.json.gz"))
