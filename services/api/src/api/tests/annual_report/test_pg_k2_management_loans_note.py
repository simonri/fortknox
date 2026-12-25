"""src/lib/bokslut/arsredovisning/__tests__/k2-management-loans-note.test.ts: ÅRL 5 kap. 18 §, the note on lån till
ledande befattningshavare. The answer stored under the disclosure matrix's id (not.lan_ledande) becomes the K2 document's
note, in the PDF and tagged in the iXBRL document."""

import re
from typing import Any
from xml.etree import ElementTree

import pytest
from api.closing.service import build_canonical_annual_report, generate_ixbrl_document
from api.tests.annual_report.report_data import pdf_text
from api.tests.closing.pg_books import seed_report_books
from api.tests.fixtures.report_books import report_books
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TITLE = "Lån till ledande befattningshavare"
CONCEPT = "se-gen-base:NotLanSakerheterAtagandenFormanLedandeBefattningshavare"
LOAN = "Bolaget har per balansdagen en fordran på en styrelseledamot om 12 000 kr."
TERMS = "Fordran löper utan ränta och återbetalas under nästa räkenskapsår."
LAW = "ÅRL 5 kap. 18 §"


async def _build(session: AsyncSession, answer: dict[str, Any] | None, *, include_ixbrl: bool = False) -> Any:
  books = report_books("aktiebolag")
  if answer is not None:
    books["arsredovisning_narratives"][0]["disclosure_answers"] = {"not.lan_ledande": answer}
  company = await seed_report_books(session, books)
  period_id = str(company.ids["fp-2025"])
  return await build_canonical_annual_report(
    session, company.company_id, period_id, include_ixbrl=include_ixbrl, generated_at="2026-02-01T10:00:00.000Z", today_iso="2026-02-01"
  )


def _titles(model: Any) -> list[str]:
  return [note["title"] for note in model["report"]["noter"]]


class TestTheK2NoteOnLoansToManagement:
  @pytest.mark.needs_stub("api.closing.service.generate_ixbrl_document")
  async def test_prints_the_stated_answer_in_the_report_and_the_pdf_and_tags_it_in_the_ixbrl_document(self, session: AsyncSession) -> None:
    model = await _build(session, {"applies": True, "confirmed": True, "text": f"{LOAN}\n\n{TERMS}"}, include_ixbrl=True)
    report = model["report"]
    assert report["accounting_framework"] == "k2"
    note = next(note for note in report["noter"] if note["title"] == TITLE)
    assert note["body"] == f"{LOAN}\n\n{TERMS}"
    assert [n["number"] for n in report["noter"]] == list(range(1, len(report["noter"]) + 1))

    pdf = pdf_text(report)
    assert TITLE in pdf
    assert "återbetalas under nästa räkenskapsår" in pdf

    xhtml = generate_ixbrl_document(model["ixbrl"])["xhtml"]
    assert f"Not {note['number']} {TITLE}" in xhtml
    # One fact that keeps both paragraphs.
    assert re.search(rf'contextRef="period0" name="{CONCEPT}"[^>]*><p>{re.escape(LOAN)}</p>\s*<p>{re.escape(TERMS)}</p></ix:nonNumeric>', xhtml)
    ElementTree.fromstring(xhtml.encode())
    # The note adds no validation issue: the same issues as the year without it.
    baseline = await _build(session, None, include_ixbrl=True)
    assert [i["code"] for i in model["validation"]["issues"]] == [i["code"] for i in baseline["validation"]["issues"]]

  @pytest.mark.needs_stub("api.reports.service.generate_trial_balance")
  async def test_prints_no_note_when_the_year_has_not_stated_it_or_stated_that_it_does_not_apply(self, session: AsyncSession) -> None:
    for answer in (None, {"applies": False}):
      model = await _build(session, answer)
      assert TITLE not in _titles(model)
      assert LAW not in "\n".join([*model["report"]["warnings"], *(model["report"].get("errors") or [])])

  @pytest.mark.needs_stub("api.reports.service.generate_trial_balance")
  async def test_blocks_the_document_when_the_year_says_it_applies_but_states_nothing_to_print(self, session: AsyncSession) -> None:
    model = await _build(session, {"applies": True})
    assert TITLE not in _titles(model)
    assert any(LAW in error for error in model["report"].get("errors") or [])
    assert len([i for i in model["validation"]["issues"] if i["severity"] == "error" and LAW in i["message"]]) == 1
