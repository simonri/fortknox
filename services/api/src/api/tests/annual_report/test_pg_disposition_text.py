"""src/lib/bokslut/arsredovisning/__tests__/disposition-text.test.ts: the sentence under "Förslag till resultatdisposition" states what
the table under it states. With a proposed dividend and no text of the board's own, the PDF and the iXBRL used to say "årets resultat
balanseras i ny räkning" beside a table that pays a dividend. The report, the PDF and the iXBRL document are built from the same books
(the small AB of trial_balance_years.py, its trial balances planted)."""

import re
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.annual_report.disposition_text import default_disposition_text, disposition_text
from api.annual_report.pdf_format import format_pdf_kronor
from api.closing.service import build_canonical_annual_report, generate_ixbrl_document
from api.corporate.disposition_sentence import NO_DIVIDEND_DISPOSITION_TEXT, is_generated_disposition_text, proposal_text_without_amounts
from api.tests.annual_report.report_company import ReportCompany, make_report_company
from api.tests.annual_report.report_data import pdf_text
from api.tests.annual_report.trial_balance_years import CURRENT, PREVIOUS
from sqlalchemy.ext.asyncio import AsyncSession

DIVIDEND = 30_000
BOARD_TEXT = "Styrelsen föreslår att vinstmedlen disponeras enligt tabellen nedan."


def _plain(text: str) -> str:
  """Amounts are grouped with a no-break space: compare on plain spaces."""
  return re.sub(r"\s+", " ", text).strip()


def _dividend_sentence(dividend: int, carried: int) -> str:
  return (
    f"Styrelsen föreslår att vinstmedlen disponeras så att {format_pdf_kronor(dividend)} kr delas ut och "
    + f"{format_pdf_kronor(carried)} kr balanseras i ny räkning."
  )


def _ixbrl_comment(model: Any) -> str | None:
  match = re.search(r'name="se-gen-base:DispositionerVinstForlustKommentar"><p>([^<]*)</p>', _xhtml(model))
  return _plain(match[1]) if match else None


def _xhtml(model: Any) -> str:
  assert model["ixbrl"], "the model carries no iXBRL input"
  return generate_ixbrl_document(model["ixbrl"])["xhtml"]


@pytest_asyncio.fixture
async def company(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> ReportCompany:
  company = await make_report_company(session, monkeypatch, years={year: (f"{year}-01-01", f"{year}-12-31") for year in ("2024", "2025")})
  company.plant_pairs({"2024": PREVIOUS, "2025": CURRENT})
  return company


async def _build(company: ReportCompany, *, filed_dividend: int | None = None, **narrative: Any) -> Any:
  await company.write_narrative(**narrative)
  company.session.expire_all()
  return await build_canonical_annual_report(
    company.session,
    company.company_id,
    str(company.periods["2025"]),
    include_ixbrl=True,
    generated_at="2026-02-01T10:00:00.000Z",
    today_iso="2026-02-01",
    proposed_dividend=None if filed_dividend is None else Decimal(filed_dividend),
  )


class TestTheDispositionSentence:
  def test_names_the_dividend_and_what_is_carried_forward_when_one_is_proposed(self) -> None:
    assert default_disposition_text(30_000, 1_066_618) == (
      "Styrelsen föreslår att vinstmedlen disponeras så att 30\u00a0000 kr delas ut och 1\u00a0036\u00a0618 kr balanseras i ny räkning."
    )

  def test_is_the_sentence_every_report_has_printed_when_none_is_proposed(self) -> None:
    assert default_disposition_text(0, 500) == NO_DIVIDEND_DISPOSITION_TEXT

  def test_states_the_dividend_in_whole_kronor_and_carries_forward_the_rest_as_the_ixbrl_table_does(self) -> None:
    assert default_disposition_text(Decimal("0.49"), 100) == NO_DIVIDEND_DISPOSITION_TEXT
    assert default_disposition_text(Decimal("0.5"), 1) == _dividend_sentence(1, 0)
    assert default_disposition_text(Decimal("30000.5"), 100_000) == _dividend_sentence(30_001, 69_999)

  def test_keeps_a_stored_text_as_written_unless_it_is_a_generated_sentence_for_other_amounts(self) -> None:
    generated = default_disposition_text(30_000, 100_000)

    def printed(stored: str | None, dividend: int = 30_000) -> str:
      return disposition_text(stored, proposed_dividend=dividend, total=100_000)

    assert printed(BOARD_TEXT) == BOARD_TEXT
    assert printed("") == ""
    assert printed(f"{NO_DIVIDEND_DISPOSITION_TEXT} ", 0) == f"{NO_DIVIDEND_DISPOSITION_TEXT} "
    assert printed(NO_DIVIDEND_DISPOSITION_TEXT) == generated
    assert printed(None) == generated
    # A dividend sentence stored for other amounts, by the editor or an API write that copied the report's text, states the current ones.
    stale = default_disposition_text(30_000, 90_000)
    assert printed(stale, 40_000) == _dividend_sentence(40_000, 60_000)
    assert printed(stale, 0) == NO_DIVIDEND_DISPOSITION_TEXT
    assert printed(f"{generated}\n") == f"{generated}\n"
    assert printed(f"{stale} Utdelningen betalas i juni.", 40_000) == f"{stale} Utdelningen betalas i juni."

  def test_knows_its_own_sentences_by_their_form_with_any_amounts_and_spacing(self) -> None:
    assert is_generated_disposition_text(f" {NO_DIVIDEND_DISPOSITION_TEXT}\n")
    assert is_generated_disposition_text(_dividend_sentence(1_250_000, -4_000))
    assert is_generated_disposition_text("Styrelsen föreslår att vinstmedlen disponeras så att 30 000 kr delas ut och 70 000 kr balanseras i ny räkning.")
    assert not is_generated_disposition_text(BOARD_TEXT)
    assert not is_generated_disposition_text("")

  def test_gives_a_reader_without_the_amounts_the_board_text_the_no_dividend_sentence_or_nothing(self) -> None:
    assert proposal_text_without_amounts(BOARD_TEXT, DIVIDEND) == BOARD_TEXT
    assert proposal_text_without_amounts(None, 0) == NO_DIVIDEND_DISPOSITION_TEXT
    assert proposal_text_without_amounts(NO_DIVIDEND_DISPOSITION_TEXT, 0) == NO_DIVIDEND_DISPOSITION_TEXT
    assert proposal_text_without_amounts(NO_DIVIDEND_DISPOSITION_TEXT, DIVIDEND) is None
    assert proposal_text_without_amounts(None, DIVIDEND) is None


@pytest.mark.asyncio
class TestAnAnnualReportThatProposesADividend:
  @pytest.mark.parametrize(
    "stored",
    [
      pytest.param(None, id="with no text of the board"),
      pytest.param(NO_DIVIDEND_DISPOSITION_TEXT, id="with the no-dividend sentence the editor saved"),
      pytest.param(_dividend_sentence(10_000, 5), id="with a dividend sentence stored for other amounts"),
    ],
  )
  async def test_states_the_dividend_in_the_sentence_of_the_report_the_pdf_and_the_ixbrl(self, company: ReportCompany, stored: str | None) -> None:
    model = await _build(company, proposed_dividend=DIVIDEND, resultatdisposition=stored)
    management = model["report"]["forvaltningsberattelse"]
    amounts = management["resultatdisposition_amounts"]
    assert amounts["proposed_dividend"] == DIVIDEND
    expected = _dividend_sentence(DIVIDEND, amounts["total"] - DIVIDEND)

    assert management["resultatdisposition"] == expected

    assert _ixbrl_comment(model) == _plain(expected)
    assert "till aktieägarna utdelas" in _xhtml(model)

    pdf = _plain(pdf_text(model["report"]))
    assert _plain(expected) in pdf
    assert "årets resultat balanseras i ny räkning" not in pdf

  async def test_states_in_the_ixbrl_sentence_the_whole_kronor_the_ixbrl_table_states_for_a_dividend_in_ore(self, company: ReportCompany) -> None:
    model = await _build(company, proposed_dividend=Decimal("30000.5"))
    disposition = model["ixbrl"]["forvaltningsberattelse"]["resultatdisposition"]
    assert disposition["utdelning"] == DIVIDEND + 1
    carried = disposition["summa"] - disposition["utdelning"]
    assert _ixbrl_comment(model) == _plain(_dividend_sentence(DIVIDEND + 1, carried))
    assert disposition["balanseras_i_ny_rakning"] == carried

  async def test_keeps_a_text_the_board_wrote(self, company: ReportCompany) -> None:
    model = await _build(company, proposed_dividend=DIVIDEND, resultatdisposition=BOARD_TEXT)
    assert model["report"]["forvaltningsberattelse"]["resultatdisposition"] == BOARD_TEXT
    assert _ixbrl_comment(model) == BOARD_TEXT


@pytest.mark.asyncio
class TestAnAnnualReportWithoutADividend:
  @pytest.mark.parametrize("stored", [None, NO_DIVIDEND_DISPOSITION_TEXT])
  async def test_says_the_result_is_carried_forward_stored_or_not(self, company: ReportCompany, stored: str | None) -> None:
    model = await _build(company, resultatdisposition=stored)
    assert model["report"]["forvaltningsberattelse"]["resultatdisposition"] == NO_DIVIDEND_DISPOSITION_TEXT
    assert _ixbrl_comment(model) == NO_DIVIDEND_DISPOSITION_TEXT

  async def test_keeps_a_stored_sentence_byte_for_byte_in_the_report_and_the_ixbrl_input_so_the_content_hash_stays(self, company: ReportCompany) -> None:
    stored = f"{NO_DIVIDEND_DISPOSITION_TEXT}\n"
    model = await _build(company, resultatdisposition=stored)
    assert model["report"]["forvaltningsberattelse"]["resultatdisposition"] == stored
    assert model["ixbrl"]["forvaltningsberattelse"]["resultatdisposition"]["kommentar"] == stored


@pytest.mark.asyncio
class TestALiveDraftFiledWithAnotherDividend:
  async def test_states_that_dividend_in_the_ixbrl_sentence_when_the_board_wrote_none(self, company: ReportCompany) -> None:
    model = await _build(company, filed_dividend=DIVIDEND)
    disposition = model["ixbrl"]["forvaltningsberattelse"]["resultatdisposition"]
    assert disposition["utdelning"] == DIVIDEND
    assert _ixbrl_comment(model) == _plain(_dividend_sentence(DIVIDEND, disposition["summa"] - DIVIDEND))

  async def test_keeps_a_text_the_board_wrote(self, company: ReportCompany) -> None:
    assert _ixbrl_comment(await _build(company, filed_dividend=DIVIDEND, resultatdisposition=BOARD_TEXT)) == BOARD_TEXT
