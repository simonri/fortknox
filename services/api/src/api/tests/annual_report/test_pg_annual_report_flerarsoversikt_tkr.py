"""src/lib/bokslut/arsredovisning/__tests__/annual-report-flerarsoversikt-tkr.test.ts: the year's choice to state the
flerårsöversikt in thousands of kronor, from the narrative row to the report, the iXBRL input and document and the PDF,
over three years of books."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.annual_report.ixbrl.whole_kronor import round_thousands
from api.annual_report.pdf_format import format_pdf_kronor
from api.closing.service import annual_report_content_hash, build_canonical_annual_report, generate_ixbrl_document
from api.tests.annual_report.report_data import pdf_text
from api.tests.closing.pg_books import BooksCompany, seed_report_books
from api.tests.fixtures.report_books import report_books
from api.tests.invoicing.pdf_doc import squeeze_ws
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.reports.service.generate_trial_balance")]


async def _build(session: AsyncSession, tkr: bool | None) -> Any:
  books = report_books("aktiebolag")
  if tkr is not None:
    books["arsredovisning_narratives"][0]["flerarsoversikt_tkr"] = tkr
  return await _model(session, await seed_report_books(session, books))


async def _model(session: AsyncSession, company: BooksCompany) -> Any:
  period_id = str(company.ids["fp-2025"])
  return await build_canonical_annual_report(session, company.company_id, period_id, generated_at="2026-02-01T10:00:00.000Z", today_iso="2026-02-01")


def _overview_facts(xhtml: str, concept: str) -> dict[str, tuple[str, str]]:
  """The tagged value of a concept in the flerårsöversikt table, per context: (text, scale)."""
  table = xhtml[xhtml.index("<th>Flerårsöversikt") :].partition("</table>")[0]
  facts: dict[str, tuple[str, str]] = {}
  for attributes, value in re.findall(r"<ix:nonFraction ([^>]*)>([^<]*)</ix:nonFraction>", table):
    if f'name="se-gen-base:{concept}"' not in attributes:
      continue
    found = dict(re.findall(r'(\w+)="([^"]*)"', attributes))
    facts[found["contextRef"]] = (("-" if found.get("sign") == "-" else "") + value, found["scale"])
  return facts


class TestAYearThatStatesItsFlerarsoversiktInTkr:
  async def test_carries_the_choice_into_the_report_and_the_ixbrl_input_the_rows_still_in_kronor(self, session: AsyncSession) -> None:
    tkr, kronor = await _build(session, True), await _build(session, False)
    management, plain = tkr["report"]["forvaltningsberattelse"], kronor["report"]["forvaltningsberattelse"]
    assert management["flerarsoversikt_tkr"] is True
    assert tkr["ixbrl"]["forvaltningsberattelse"]["flerarsoversikt_tkr"] is True
    # The choice changes how the figures are stated, never the figures.
    assert management["flerarsoversikt"] == plain["flerarsoversikt"]
    assert tkr["ixbrl"]["forvaltningsberattelse"]["flerarsoversikt"] == kronor["ixbrl"]["forvaltningsberattelse"]["flerarsoversikt"]
    assert tkr["report"]["resultatrakning"] == kronor["report"]["resultatrakning"]
    assert tkr["ixbrl"]["rr"] == kronor["ixbrl"]["rr"]
    # The cross-document check still passes: both documents read one set of figures.
    assert "AR-IXBRL-STATEMENT-MISMATCH" not in [issue["code"] for issue in tkr["validation"]["issues"]]

  async def test_states_the_same_tkr_figures_in_the_ixbrl_document_and_in_the_pdf(self, session: AsyncSession) -> None:
    model = await _build(session, True)
    rows = model["report"]["forvaltningsberattelse"]["flerarsoversikt"]
    # The books hold three years with figures worth rounding.
    assert [row["year"] for row in rows] == ["2023", "2024", "2025"]
    assert any(row["net_revenue"] % 1000 or row["result_after_financial"] % 1000 for row in rows)

    xhtml = generate_ixbrl_document(model["ixbrl"])["xhtml"]
    assert "<th>Flerårsöversikt (tkr)</th>" in xhtml
    net, result = _overview_facts(xhtml, "Nettoomsattning"), _overview_facts(xhtml, "ResultatEfterFinansiellaPoster")
    pdf = pdf_text(model["report"])
    assert "Flerårsöversikt (tkr)" in pdf

    # Newest first in the document (period0 is the year), oldest first in the PDF.
    for index, row in enumerate(reversed(rows)):
      net_tkr = squeeze_ws(format_pdf_kronor(round_thousands(row["net_revenue"])))
      result_tkr = squeeze_ws(format_pdf_kronor(round_thousands(row["result_after_financial"])))
      assert net[f"period{index}"] == (net_tkr, "0" if row["net_revenue"] == 0 else "3")
      assert result[f"period{index}"] == (result_tkr, "0" if row["result_after_financial"] == 0 else "3")
      soliditet = "-" if row["soliditet_pct"] is None else f"{Decimal(row['soliditet_pct']):.1f}"
      assert f"{row['year']} {net_tkr} {result_tkr} {soliditet}" in pdf


class TestAYearThatDoesNot:
  async def test_has_no_key_for_it_in_the_report_or_the_ixbrl_input(self, session: AsyncSession) -> None:
    for tkr in (False, None):
      model = await _build(session, tkr)
      assert "flerarsoversikt_tkr" not in model["report"]["forvaltningsberattelse"]
      assert "flerarsoversikt_tkr" not in model["ixbrl"]["forvaltningsberattelse"]
      assert "<th>Flerårsöversikt (kr)</th>" in generate_ixbrl_document(model["ixbrl"])["xhtml"]

  async def test_keeps_its_content_hash_and_a_year_that_turns_tkr_on_gets_another(self, session: AsyncSession) -> None:
    company = await seed_report_books(session, report_books("aktiebolag"))

    async def content_hash(tkr: bool) -> str:
      choice = "UPDATE arsredovisning_narratives SET flerarsoversikt_tkr = :tkr WHERE company_id = :company AND fiscal_period_id = :period"
      await session.execute(text(choice), {"tkr": tkr, "company": company.company_id, "period": company.ids["fp-2025"]})
      session.expire_all()
      return annual_report_content_hash(await _model(session, company))

    before = annual_report_content_hash(await _model(session, company))
    assert await content_hash(False) == before
    assert await content_hash(True) != before
