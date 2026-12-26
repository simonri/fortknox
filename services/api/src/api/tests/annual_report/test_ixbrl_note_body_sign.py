"""A negative amount in a note body: the iXBRL document's minus and the PDF's (src/lib/bokslut/ixbrl/__tests__/note-body-sign.test.ts)."""

import re

import pytest
from api.annual_report.ledger_fixed_asset_notes import build_tangible_impairment_note
from api.annual_report.types import NoteEntry
from api.common.pdf.number_text import pdf_text_deep
from api.tests.annual_report.ixbrl_inputs import assert_well_formed, generate, make_input


@pytest.fixture
def note() -> NoteEntry:
  """A write-down booked by hand, outside the register: 6 000 kr at the start of the year."""
  row = {
    "account_number": "1228",
    "account_name": "Ackumulerade nedskrivningar på inventarier",
    "opening_debit": 0,
    "opening_credit": 6000,
    "period_debit": 0,
    "period_credit": 0,
    "closing_debit": 0,
    "closing_credit": 6000,
  }
  note = build_tangible_impairment_note([row], 7)
  assert note is not None
  return note


def test_prints_in_the_ixbrl_with_the_documents_minus_sign(note: NoteEntry) -> None:
  ixbrl = make_input()
  ixbrl["noter"].append(note)
  xhtml = generate(ixbrl)["xhtml"]
  text = xhtml[xhtml.index(f"Not {note['number']} Nedskrivningar av anläggningstillgångar") :]
  assert re.search(r"Ingående nedskrivningar: \u22126\s000 kr", text)
  assert not re.search(r": -\d", text)
  assert_well_formed(xhtml)


def test_prints_with_a_hyphen_in_the_pdf_whose_font_has_no_minus_sign(note: NoteEntry) -> None:
  body = pdf_text_deep(note["body"])
  assert re.search(r"Ingående nedskrivningar: -6\s000 kr", body)
  assert "\u2212" not in body
