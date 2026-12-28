"""Port of src/lib/reports/__tests__/behandlingshistorik-pdf-template.test.ts. The words of the document are held to Accounted's in
tests/parity/reports/test_parity_behandlingshistorik.py."""

from datetime import UTC, datetime, timedelta

import pypdfium2
import pytest
from api.reports.behandlingshistorik_pdf import pdf_text, render_behandlingshistorik_pdf
from api.reports.behandlingshistorik_types import BEHANDLINGSHISTORIK_CATEGORIES, BehandlingshistorikEvent, BehandlingshistorikReport

EVENT: BehandlingshistorikEvent = {
  "id": "e1",
  "occurred_at": "2026-03-10T09:30:00.000Z",
  "category": "verifikation",
  "code": "journal_entry.committed",
  "event": "Verifikation bokförd",
  "object": "A12",
  "actor": {"type": "user", "user_id": "user-1", "label": "anna@example.se"},
  "details": ["Datum: 2026-03-09", "Text: Hyra mars", "Källa: Manuell"],
  "source": "journal_entries",
  "count": 1,
}
EVENTS: list[BehandlingshistorikEvent] = [
  {**EVENT, "id": "a1", "category": "kontoplan", "event": "Kontoplan upplagd", "object": "41 konton", "details": ["Konton 1510 till 8410"], "count": 41},
  {
    **EVENT,
    "id": "a2",
    "category": "installningar",
    "event": "Företagsinställningar ändrade",
    "object": None,
    "details": ["Momsperiod: Kvartal → Helår"],
  },
  EVENT,
  {
    **EVENT,
    "id": "e3",
    "object": "A14",
    "verified": {"role": "authenticated", "user_id": "user-1", "label": "Inloggad användare: anna@example.se"},
  },
  {**EVENT, "id": "b1", "category": "beslut", "event": "Förslag valt", "object": "Banktransaktion", "source": "suggestion_log"},
]


def report(events: list[BehandlingshistorikEvent]) -> BehandlingshistorikReport:
  return {
    "company": {"name": "Testbolaget AB", "org_number": "5566778899"},
    "period": {"id": "p", "name": "Räkenskapsår 2026", "start": "2026-01-01", "end": "2026-12-31"},
    "range": {"from": "2026-01-01", "to": "2026-12-31"},
    "mode": "fiscal_year",
    "generated_at": "2026-08-21T12:00:00.000Z",
    "app_version": "abc123def456",
    "total_events": len(events),
    "by_category": {c: sum(e["category"] == c for e in events) for c in BEHANDLINGSHISTORIK_CATEGORIES},
    "events": events,
    "category_filter": None,
  }


async def printed(document: BehandlingshistorikReport) -> list[str]:
  """The text of each page, every run of space-like characters one space."""
  body = await render_behandlingshistorik_pdf(document)
  assert body.startswith(b"%PDF-")
  return [" ".join(page.get_textpage().get_text_range().split()) for page in pypdfium2.PdfDocument(body)]


class TestPdfText:
  def test_maps_glyphs_the_bundled_helvetica_lacks_to_ascii(self) -> None:
    assert pdf_text("Momsperiod: Kvartal → Helår") == "Momsperiod: Kvartal -> Helår"
    assert pdf_text("−1 200,00") == "-1 200,00"
    assert pdf_text("åäö ÅÄÖ … ·") == "åäö ÅÄÖ … ·"


@pytest.mark.asyncio
class TestBehandlingshistorikPdf:
  async def test_renders_a_valid_pdf_with_every_section_decisions_included(self) -> None:
    text = " ".join(await printed(report(EVENTS)))
    system, vouchers, decisions = (
      text.index(t) for t in ("Ändringar i bokföringssystemet", "Bokföringsposter i registreringsordning", "Beslut och förslag Beslut om")
    )
    assert system < text.index("Kontoplan upplagd") < text.index("Kvartal -> Helår") < vouchers < text.index("A14") < decisions < text.index("Förslag valt")
    assert "Verifikationer 2 · Kontoplan 1 · Inställningar 1 · Beslut och förslag 1" in text
    assert "Verifierat av databasen: Inloggad användare: anna@example.se" in text
    assert "Datum: 2026-03-09 · Text: Hyra mars · Källa: Manuell" in text

  async def test_renders_an_empty_report_and_a_category_filtered_date_range(self) -> None:
    assert " ".join(await printed(report([]))).count("Inga händelser i urvalet.") == 3
    filtered: BehandlingshistorikReport = {
      **report(EVENTS),
      "mode": "date_range",
      "range": {"from": "2026-03-01", "to": "2026-03-31"},
      "category_filter": ["verifikation"],
      "app_version": None,
    }
    text = " ".join(await printed(filtered))
    assert "Urval: 2026-03-01 till 2026-03-31 · Kategori: Verifikationer" in text
    assert "okänd" in text

  async def test_paginates_a_long_report_without_splitting_rows(self) -> None:
    start = datetime(2026, 1, 1, 8, tzinfo=UTC)
    events: list[BehandlingshistorikEvent] = [
      {
        **EVENT,
        "id": f"e{i}",
        "object": f"A{i + 1}",
        "occurred_at": (start + timedelta(hours=i)).isoformat(),
        "details": ["Datum: 2026-01-01", f"Text: Rad {i}{' med en ganska lång beskrivning som ska radbrytas i detaljkolumnen' * 6}", f"Slut: rad{i}"],
      }
      for i in range(220)
    ]
    pages = [page.split() for page in await printed(report(events))]
    assert len(pages) > 3
    assert all("TIDPUNKT" in page for page in pages)
    for i in range(220):
      [page] = [page for page in pages if f"A{i + 1}" in page]
      assert f"rad{i}" in page
