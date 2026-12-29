"""The aktiebok, a holder's extract and an aktiebrev as PDF files: what the parity of their texts leaves out."""

import re
from typing import Any

import pypdfium2
import pytest
from api.corporate import pdf, pdf_data, register_state
from api.tests.corporate.test_derived import EVENTS, ROLES, ev, register_data

COMPANY: pdf_data.PdfCompany = {"name": "Testbolaget AB", "org_number": "5560000001"}


def _pages(content: bytes) -> list[Any]:
  assert content.startswith(b"%PDF")
  return list(pypdfium2.PdfDocument(content))


def _text(page: Any) -> str:
  return " ".join(page.get_textpage().get_text_range().split())


@pytest.mark.asyncio
async def test_the_aktiebok_prints_on_its_side_with_the_history_on_pages_of_its_own() -> None:
  notes = [ev(f"n{number}", number, "anteckning", "2026-01-01", note="Hembud avslutat") for number in range(7, 60)]
  data = pdf_data.build_aktiebok_pdf_data({**register_data(), "events": [*EVENTS, *notes]}, ROLES, COMPANY, generated_at="2026-10-30")
  register, *history = _pages(await pdf.render_aktiebok_pdf(data))
  assert len(history) > 1
  assert "Testbolaget AB, 556000-0001 Aktiebok per 2026-10-29" in _text(register)
  assert "Anna Ek *" in _text(register)
  for number, page in enumerate([register, *history], 1):
    assert page.get_width() > page.get_height()
    assert f"Utskriven 2026-10-30 Sida {number} av {len(history) + 1}" in _text(page)
  for page in history:
    assert "Aktiebokens historik" in _text(page)
    assert "Nr Datum Införd Anteckning" in _text(page)


def test_a_corrected_entry_stands_struck_out() -> None:
  data = pdf_data.build_aktiebok_pdf_data(register_data(), ROLES, COMPANY, generated_at="2026-10-30")
  assert re.findall(r'<td class="struck">(Överlåtelse).* \(rättad\)</td>', pdf.render_aktiebok_html(data)) == ["Överlåtelse"]


@pytest.mark.asyncio
async def test_a_holders_extract_prints_on_its_side() -> None:
  data = pdf_data.build_holder_extract_data(register_data(), "bo", COMPANY, generated_at="2026-10-30")
  assert data is not None
  (page,) = _pages(await pdf.render_holder_extract_pdf(data))
  assert page.get_width() > page.get_height()
  assert "Per 2026-10-29 äger Bo Holding AB 250 av bolagets 1 000 aktier, 25,00 % av kapitalet och 25,00 % av rösterna." in _text(page)


@pytest.mark.asyncio
async def test_an_aktiebrev_prints_on_one_standing_page() -> None:
  on_issue = register_state.replay_share_register(EVENTS, "2020-02-01")
  data = pdf_data.build_aktiebrev_data(EVENTS[3], register_data(), on_issue, ROLES, COMPANY)
  assert data is not None
  (page,) = _pages(await pdf.render_aktiebrev_pdf(data))
  assert page.get_height() > page.get_width()
  assert "Aktier: 500 aktier av serie A (Stamaktier), nummer 1-500" in _text(page)
  assert "Anna Ek Styrelseordförande" in _text(page)
