"""src/lib/bokslut/arsredovisning/__tests__/arsredovisning-pdf-sign.test.ts: issue #1982, a loss printed as a profit. The
TS read the byte Helvetica draws for U+2212; WeasyPrint's font has the glyph, so what is asserted here is that the file
carries the ASCII hyphen everywhere and never U+2212."""

import pytest
from api.annual_report.pdf_document import Text, render_arsredovisning_html
from api.annual_report.signatures_pdf import draft_pateckning_note, e_signing_pateckning_note
from api.common.pdf.number_text import UNICODE_MINUS, pdf_text_deep
from api.companies.entity_type import EntityType, revisorspateckning_lagrum
from api.tests.annual_report.report_data import Row, loss_year_data, pdf_text

FRAMEWORKS = pytest.mark.parametrize("framework", ["k2", "k3"])
NBSP = chr(0x00A0)


class TestTheSignOfALoss:
  @FRAMEWORKS
  def test_prints_the_loss_rows_signed(self, framework: str) -> None:
    text = pdf_text(loss_year_data(framework))
    assert "Årets resultat -4 684" in text
    assert "Summa fritt eget kapital -4 684" in text
    assert UNICODE_MINUS not in text
    assert "20 316" in text
    assert "25 000" in text


class TestAMinusTypedIntoATextCrm1887:
  @staticmethod
  def _typed(framework: str) -> Row:
    data = loss_year_data(framework)

    def amount(rest: str) -> str:
      return f"{UNICODE_MINUS}7{NBSP}{rest}"

    data["forvaltningsberattelse"] |= {
      "description": f"Resultatet blev {amount('301')} kr.",
      "important_events": f"Kursförlust {amount('302')} kr.",
      "resultatdisposition": f"Förlusten {amount('303')} kr balanseras.",
    }
    data["noter"] = [{"number": 1, "title": "Resultat", "body": f"Årets resultat {amount('304')} kr."}]
    return data

  @FRAMEWORKS
  def test_management_report_disposition_and_notes_print_the_sign(self, framework: str) -> None:
    text = pdf_text(self._typed(framework), mode="signing")
    assert "-7 301" in text
    assert "-7 302" in text
    # Twice: the proposal, and the stämma's decision quoting it in the intyg.
    assert text.count("-7 303") == 2
    assert "-7 304" in text
    assert UNICODE_MINUS not in text

  def test_only_the_conversion_puts_the_hyphen_there(self) -> None:
    """Guards the tests above: a text that skips pdf_text_deep reaches the page with U+2212."""
    from api.annual_report.arsredovisning_pdf import arsredovisning_document

    typed = f"{UNICODE_MINUS}7{NBSP}305"
    document = arsredovisning_document(loss_year_data("k2"))
    document.sections[0].blocks.append(Text(typed))
    assert typed in render_arsredovisning_html(document)
    assert pdf_text_deep(typed) == f"-7{NBSP}305"


class TestTheRevisorspateckning:
  """The revisorspåteckning (ABL 9 kap. 28 §): below the board's signatures, never one of them."""

  @staticmethod
  def _audited(framework: str) -> Row:
    return loss_year_data(framework) | {
      "signatures": [
        {"role": "Styrelseledamot", "name": "Karl Karlsson", "signed_at": "2026-02-20T10:00:00Z"},
        {"role": "Huvudansvarig revisor", "name": "Rita Revisor", "signed_at": "2026-02-24T10:00:00Z"},
      ],
      "auditor_pateckning": {"required": True, "firm_name": "Revisionsbyran AB", "opinion": "avstyrkt_br"},
    }

  @FRAMEWORKS
  def test_prints_the_dated_pateckning_the_sentence_and_the_firm_on_the_signing_copy(self, framework: str) -> None:
    text = pdf_text(self._audited(framework), mode="signing")
    assert "Vår revisionsberättelse" in text
    assert "2026-02-24" in text
    assert "avstyrkt att balansräkningen" in text
    assert "Revisionsbyran AB" in text
    # Once: in the påteckning, never among the board's signatures.
    assert text.count("Huvudansvarig revisor") == 1
    # The board's datering is the board's signature, not the revisor's.
    assert "2026-02-20" in text

  @pytest.mark.parametrize(("form", "lagrum"), [("aktiebolag", "ABL 9 kap. 28 §"), ("ekonomisk_forening", "8 kap. 32 § lagen om ekonomiska föreningar")])
  def test_cites_the_provision_of_the_form(self, form: EntityType, lagrum: str) -> None:
    assert revisorspateckning_lagrum(form) == lagrum
    assert f"({lagrum})" in draft_pateckning_note(revisorspateckning_lagrum(form))
    assert f"({lagrum})" in e_signing_pateckning_note(revisorspateckning_lagrum(form))

  @pytest.mark.parametrize("form", ["enskild_firma", "ideell_forening"])
  def test_cites_no_provision_for_a_form_without_one(self, form: EntityType) -> None:
    assert revisorspateckning_lagrum(form) is None
    assert "§" not in draft_pateckning_note(None)
    assert "§" not in e_signing_pateckning_note(None)

  def test_prints_the_forenings_own_provision_on_its_draft_never_abl(self) -> None:
    data = self._audited("k2")
    data["company"] |= {"name": "Testföreningen ek. för.", "entity_type": "ekonomisk_forening"}
    text = pdf_text(data, mode="draft")
    assert "8 kap. 32 § lagen om ekonomiska föreningar" in text
    assert "ABL" not in text

  def test_prints_nothing_for_a_company_without_a_revisor(self) -> None:
    assert "Revisorsp" not in pdf_text(loss_year_data("k2"), mode="signing")
